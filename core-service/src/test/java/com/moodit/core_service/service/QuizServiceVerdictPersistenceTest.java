package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.moodit.core_service.dto.SubmittedAnswerDTO;
import com.moodit.core_service.exception.CodeVerificationNeedsReviewException;
import com.moodit.core_service.model.Attempt;
import com.moodit.core_service.model.Course;
import com.moodit.core_service.model.Language;
import com.moodit.core_service.model.QType;
import com.moodit.core_service.model.Question;
import com.moodit.core_service.model.Quiz;
import com.moodit.core_service.model.Submission;
import com.moodit.core_service.model.SubmissionTestCase;
import com.moodit.core_service.model.TestCase;
import com.moodit.core_service.model.User;
import com.moodit.core_service.realtime.RealtimeEventPublisher;
import com.moodit.core_service.repository.AttemptRepository;
import com.moodit.core_service.repository.CourseRepository;
import com.moodit.core_service.repository.LanguageRepository;
import com.moodit.core_service.repository.QTypeRepository;
import com.moodit.core_service.repository.QuizRepository;
import com.moodit.core_service.repository.SubmissionRepository;
import com.moodit.core_service.repository.SubmissionTestCaseRepository;
import com.moodit.core_service.repository.UserRepository;
import java.time.LocalDateTime;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.data.jpa.test.autoconfigure.DataJpaTest;
import org.springframework.boot.jpa.test.autoconfigure.TestEntityManager;
import org.springframework.context.ApplicationEventPublisher;
import org.junit.jupiter.api.AfterEach;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;
import com.fasterxml.jackson.databind.ObjectMapper;

/**
 * Verdicts de code ({@code Submission_Test_Case}) écrits par un VRAI JPA (#116) : les tests
 * unitaires mockent les dépôts, et ne voient ni le mapping (clé composite, cascade, orphanRemoval)
 * ni ce que relit une transaction suivante — verdicts gardés, notation manuelle, relance, quiz
 * formatif, et le score recalculé à partir de ces lignes. Le test n'est PAS transactionnel : la correction ouvre ses
 * propres transactions (REQUIRES_NEW dans failGrading), qui ne verraient pas des données non
 * validées — chaque étape est donc vraiment validée, comme en production.
 */
@DataJpaTest
@Transactional(propagation = Propagation.NOT_SUPPORTED)
class QuizServiceVerdictPersistenceTest {

  @Autowired private AttemptRepository attemptRepository;
  @Autowired private SubmissionRepository submissionRepository;
  @Autowired private SubmissionTestCaseRepository submissionTestCaseRepository;
  @Autowired private UserRepository userRepository;
  @Autowired private PlatformTransactionManager transactionManager;
  @Autowired private TestEntityManager em;

  private final ObjectMapper objectMapper = new ObjectMapper();
  private final ExecutionClient executionClient = mock(ExecutionClient.class);
  private QuizService quizService;

  private Integer quizId;
  private Integer attemptId;
  private Integer graded1;
  private Integer graded2;
  private Integer blocked;
  private Integer blockedQuestion;

  private void inTx(Runnable work) {
    new TransactionTemplate(transactionManager).executeWithoutResult(status -> work.run());
  }

  @AfterEach
  void cleanUp() {
    inTx(() -> {
      for (String entity : List.of("SubmissionTestCase", "Submission", "Attempt", "TestCase",
          "Question", "Quiz", "Course", "User", "Language", "QType")) {
        em.getEntityManager().createQuery("delete from " + entity).executeUpdate();
      }
    });
  }

  @BeforeEach
  void setUp() {
    quizService =
        new QuizService(
            mock(QuizRepository.class),
            mock(CourseRepository.class),
            mock(QTypeRepository.class),
            mock(LanguageRepository.class),
            submissionRepository,
            submissionTestCaseRepository,
            attemptRepository,
            userRepository,
            objectMapper,
            mock(RealtimeEventPublisher.class),
            executionClient,
            transactionManager,
            mock(ApplicationEventPublisher.class),
            mock(AuditLogService.class),
            mock(QuizItemObfuscator.class),
            mock(com.moodit.core_service.repository.GradingFailureRepository.class));

    inTx(this::seed);
    when(executionClient.grade(eq("Python"), any(), any(), any(), any()))
        .thenReturn(verdictsOf(true, false));
    when(executionClient.grade(eq("Go"), any(), any(), any(), any()))
        .thenThrow(new CodeVerificationNeedsReviewException("cas c : API absente"));
  }

  private void seed() {
    QType code = new QType();
    code.setName("Code");
    em.persist(code);
    Language python = language("Python");
    Language go = language("Go");

    Course course = new Course();
    course.setTitle("Cours");
    course.setCode("V1");
    em.persist(course);
    Quiz quiz = new Quiz();
    quiz.setTitle("Quiz");
    quiz.setIsDaily(false);
    quiz.setIsPublished(true);
    quiz.setAllowRetry(false);
    quiz.setPosition(0);
    quiz.setCreatedAt(LocalDateTime.of(2026, 9, 1, 10, 0));
    quiz.setCourse(course);
    // manual_review NON posé : la colonne est NOT NULL, la valeur par défaut de l'entité
    // (relecture) doit suffire.
    em.persist(quiz);
    quizId = quiz.getId();

    Question first = codeQuestion(quiz, code, python, 0);
    graded1 = testCase(first, "a").getId();
    graded2 = testCase(first, "b").getId();
    Question second = codeQuestion(quiz, code, go, 1);
    blocked = testCase(second, "c").getId();
    blockedQuestion = second.getId();

    User student = new User();
    student.setUsername("etu");
    student.setFirstName("Eva");
    student.setLastName("Test");
    student.setEmail("etu@test.ca");
    student.setPasswordHash("hash");
    em.persist(student);
    Attempt attempt = new Attempt();
    attempt.setQuiz(quiz);
    attempt.setUser(student);
    attempt.setAttemptNo(1);
    attempt.setStatus("pending");
    em.persist(attempt);
    attemptId = attempt.getId();
    submission(attempt, student, first, "print(1)");
    submission(attempt, student, second, "package main");
  }

  @Test
  @DisplayName("Question bloquée : verdicts des autres gardés en base, puis notation manuelle et relance")
  void keptVerdicts_manualGrade_thenRegrade_survive_a_real_flush() {
    quizService.gradeAttempt(attemptId);

    Attempt review = attemptRepository.findById(attemptId).orElseThrow();
    assertThat(review.getStatus()).isEqualTo(QuizService.REVIEW);
    // Pendant la revue, l'étudiant voit sa tentative sans note.
    // (Service hors proxy Spring : la transaction de lecture est ouverte ici.)
    // Il voit aussi QUELLE question attend l'enseignant (#116) : la seule bloquée.
    inTx(() -> assertThat(quizService.getMyAttempts(quizId, "etu@test.ca"))
        .singleElement().satisfies(a -> {
          assertThat(a.getEarned()).isNull();
          assertThat(a.getReviewQuestionIds()).containsExactly(blockedQuestion);
        }));
    assertThat(review.getReviewReason()).isEqualTo("Question 2 — cas c : API absente");
    assertThat(verdicts()).containsExactlyInAnyOrderEntriesOf(Map.of(graded1, true, graded2, false));

    // L'enseignant note la seule question bloquée : les verdicts gardés ne sont pas réécrits.
    quizService.gradeAttemptManually(quizId, attemptId, Map.of(blocked, true));
    assertThat(attemptRepository.findById(attemptId).orElseThrow().getStatus()).isEqualTo("done");
    assertThat(verdicts())
        .containsExactlyInAnyOrderEntriesOf(Map.of(graded1, true, graded2, false, blocked, true));
    // Raisons gardées en base pour l'étudiant (#116, V10) : celle d'execution-service pour le cas
    // faux corrigé automatiquement, aucune pour un cas réussi.
    assertThat(reasons()).containsEntry(graded2, CodeVerdict.FAILED).containsEntry(graded1, null)
        .containsEntry(blocked, null);
    inTx(() -> assertThat(quizService.getMyAttempts(quizId, "etu@test.ca"))
        .singleElement().satisfies(a -> assertThat(a.getReviewQuestionIds()).isNull()));
    // Score relu en base : 1 cas sur 2 de la question 1 (2/4) + la question notée à la main (4/4).
    inTx(() -> assertThat(quizService.getAttemptResult(attemptId, "etu@test.ca").getEarned())
        .isEqualTo(6.0));
  }

  @Test
  @DisplayName("Relance d'une tentative à revoir : les verdicts gardés sont supprimés en base")
  void regrade_deletes_kept_verdicts() {
    quizService.gradeAttempt(attemptId);
    assertThat(verdicts()).hasSize(2);

    quizService.regradeAttempt(quizId, attemptId);
    assertThat(verdicts()).isEmpty();
    assertThat(attemptRepository.findById(attemptId).orElseThrow().getStatus()).isEqualTo("pending");
  }

  @Test
  @DisplayName("Quiz formatif : la question bloquée vaut 0 en base, la tentative est notée")
  void formative_quiz_scores_zero_in_the_database() {
    inTx(() -> attemptRepository.findById(attemptId).orElseThrow().getQuiz().setManualReview(false));

    quizService.gradeAttempt(attemptId);
    assertThat(attemptRepository.findById(attemptId).orElseThrow().getStatus()).isEqualTo("done");
    assertThat(verdicts())
        .containsExactlyInAnyOrderEntriesOf(Map.of(graded1, true, graded2, false, blocked, false));
    // Raison montrée à l'étudiant : la question n'a pas pu être corrigée automatiquement.
    assertThat(reasons()).containsEntry(blocked, CodeVerdict.NOT_GRADED);
  }

  @Test
  @DisplayName("Examen : des cas jamais lancés (budget épuisé) envoient la question à l'enseignant, pas un 0")
  void exam_unrun_cases_go_to_review_formative_keeps_zero() {
    when(executionClient.grade(eq("Python"), any(), any(), any(), any()))
        .thenReturn(java.util.List.of(CodeVerdict.pass(), CodeVerdict.fail(CodeVerdict.BUDGET)));

    quizService.gradeAttempt(attemptId);
    Attempt review = attemptRepository.findById(attemptId).orElseThrow();
    assertThat(review.getStatus()).isEqualTo(QuizService.REVIEW);
    assertThat(review.getReviewReason()).contains("Question 1 — 1 cas non évalué(s)");
    // Aucun verdict gardé pour la question 1 (ni pour la 2, bloquée) : l'enseignant les donne.
    assertThat(verdicts()).isEmpty();

    // Quiz formatif : le cas non lancé vaut 0, avec sa raison, et la tentative est notée.
    quizService.regradeAttempt(quizId, attemptId);
    inTx(() -> attemptRepository.findById(attemptId).orElseThrow().getQuiz().setManualReview(false));
    quizService.gradeAttempt(attemptId);
    assertThat(attemptRepository.findById(attemptId).orElseThrow().getStatus()).isEqualTo("done");
    assertThat(reasons()).containsEntry(graded1, null).containsEntry(graded2, CodeVerdict.BUDGET);
  }

  @Test
  @DisplayName("Examen : un code refusé avant le harnais (nom réservé) part en relecture, pas un 0")
  void exam_refused_case_goes_to_review() {
    when(executionClient.grade(eq("Python"), any(), any(), any(), any()))
        .thenReturn(java.util.List.of(CodeVerdict.pass(), CodeVerdict.fail(CodeVerdict.REFUSED)));

    quizService.gradeAttempt(attemptId);
    Attempt review = attemptRepository.findById(attemptId).orElseThrow();
    assertThat(review.getStatus()).isEqualTo(QuizService.REVIEW);
    assertThat(review.getReviewReason()).contains("Question 1 — 1 cas non évalué(s)", "nom réservé");
  }

  @Test
  @DisplayName("Quiz formatif : un temps limite dépassé est dit à l'étudiant, relu depuis la base")
  void formative_quiz_time_limit_reason_reaches_the_student() {
    inTx(() -> attemptRepository.findById(attemptId).orElseThrow().getQuiz().setManualReview(false));
    when(executionClient.grade(eq("Go"), any(), any(), any(), any()))
        .thenThrow(new CodeVerificationNeedsReviewException("cas c : temps limite",
            java.util.List.of(CodeVerdict.TIME_LIMIT)));

    quizService.gradeAttempt(attemptId);
    assertThat(reasons()).containsEntry(blocked, CodeVerdict.TIME_LIMIT);
    inTx(() -> assertThat(quizService.getAttemptResult(attemptId, "etu@test.ca").getQuestions())
        .filteredOn(q -> blockedQuestion.equals(q.getQuestionId()))
        .singleElement()
        .satisfies(q -> assertThat(q.getTests()).containsExactly(
            new com.moodit.core_service.dto.CodingTestResultDTO("c", false, 1, CodeVerdict.TIME_LIMIT, null))));
  }

  @Test
  @DisplayName("Quiz formatif à deux cas : chaque raison va à SON cas, un cas réussi devient « non corrigé »")
  void formative_quiz_reasons_follow_the_case_order() {
    inTx(() -> attemptRepository.findById(attemptId).orElseThrow().getQuiz().setManualReview(false));
    // Ordre des harnais : a (réussi dans le 502, raison null), puis b (temps limite).
    java.util.List<String> caseReasons = new java.util.ArrayList<>();
    caseReasons.add(null);
    caseReasons.add(CodeVerdict.TIME_LIMIT);
    when(executionClient.grade(eq("Python"), any(), any(), any(), any()))
        .thenThrow(new CodeVerificationNeedsReviewException("b : temps limite", caseReasons));

    quizService.gradeAttempt(attemptId);
    assertThat(reasons()).containsEntry(graded1, CodeVerdict.NOT_GRADED)
        .containsEntry(graded2, CodeVerdict.TIME_LIMIT);
    inTx(() -> assertThat(quizService.getAttemptResult(attemptId, "etu@test.ca").getQuestions().get(0).getTests())
        .containsExactly(
            new com.moodit.core_service.dto.CodingTestResultDTO("a", false, 1, CodeVerdict.NOT_GRADED, null),
            new com.moodit.core_service.dto.CodingTestResultDTO("b", false, 1, CodeVerdict.TIME_LIMIT, null)));
  }

  @Test
  @DisplayName("Erreur de compilation du code seul : texte gardé en base et relu pour l'étudiant")
  void compile_error_detail_round_trips_through_the_database() {
    when(executionClient.grade(eq("Python"), any(), any(), any(), any()))
        .thenReturn(java.util.List.of(CodeVerdict.pass(),
            new CodeVerdict(false, CodeVerdict.COMPILE_ERROR, "x.c:1: error")));

    quizService.gradeAttempt(attemptId);
    assertThat(submissionTestCaseRepository.findAll())
        .filteredOn(v -> v.getTestCase().getId().equals(graded2))
        .singleElement()
        .satisfies(v -> {
          assertThat(v.getReason()).isEqualTo(CodeVerdict.COMPILE_ERROR);
          assertThat(v.getReasonDetail()).isEqualTo("x.c:1: error");
        });
    // Question 2 (Go) encore à revoir : on la note à la main pour lire le résultat.
    quizService.gradeAttemptManually(quizId, attemptId, Map.of());
    inTx(() -> assertThat(quizService.getAttemptResult(attemptId, "etu@test.ca").getQuestions().get(0).getTests())
        .contains(new com.moodit.core_service.dto.CodingTestResultDTO(
            "b", false, 1, CodeVerdict.COMPILE_ERROR, "x.c:1: error")));
  }

  @Test
  @DisplayName("Notation manuelle : un cas non réussi porte la raison « noté par l'enseignant »")
  void manual_grade_failure_is_marked_as_teacher() {
    quizService.gradeAttempt(attemptId);
    quizService.gradeAttemptManually(quizId, attemptId, Map.of());
    assertThat(reasons()).containsEntry(blocked, CodeVerdict.TEACHER);
  }

  private Map<Integer, String> reasons() {
    Map<Integer, String> out = new java.util.HashMap<>();
    for (SubmissionTestCase v : submissionTestCaseRepository.findAll()) {
      out.put(v.getTestCase().getId(), v.getReason());
    }
    return out;
  }

  private Map<Integer, Boolean> verdicts() {
    Map<Integer, Boolean> out = new java.util.HashMap<>();
    for (SubmissionTestCase v : submissionTestCaseRepository.findAll()) {
      out.put(v.getTestCase().getId(), v.getPassed());
    }
    return out;
  }

  private Language language(String name) {
    Language l = new Language();
    l.setName(name);
    em.persist(l);
    return l;
  }

  private Question codeQuestion(Quiz quiz, QType type, Language language, int order) {
    Question q = new Question();
    q.setPrompt("Question " + order);
    q.setQType(type);
    q.setTotalScore(4.0);
    q.setOrderIndex(order);
    q.setLanguage(language);
    q.setQuiz(quiz);
    em.persist(q);
    return q;
  }

  private TestCase testCase(Question q, String name) {
    TestCase tc = new TestCase();
    tc.setName(name);
    tc.setHarnessCode("return true");
    tc.setWeight(1);
    tc.setQuestion(q);
    em.persist(tc);
    return tc;
  }

  private void submission(Attempt attempt, User user, Question q, String code) {
    Submission s = new Submission();
    s.setAttempt(attempt);
    s.setUser(user);
    s.setQuestion(q);
    try {
      s.setContent(objectMapper.writeValueAsString(
          SubmittedAnswerDTO.builder().questionId(q.getId()).code(code).build()));
    } catch (com.fasterxml.jackson.core.JsonProcessingException e) {
      throw new IllegalStateException(e);
    }
    em.persist(s);
  }

    /** Verdicts d'exécution (réussi ou « faux »), dans l'ordre des harnais. */
    private static java.util.List<CodeVerdict> verdictsOf(boolean... passed) {
        java.util.List<CodeVerdict> out = new java.util.ArrayList<>();
        for (boolean p : passed) out.add(CodeVerdict.of(p));
        return out;
    }
}
