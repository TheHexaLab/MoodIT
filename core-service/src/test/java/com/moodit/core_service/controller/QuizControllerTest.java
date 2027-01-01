package com.moodit.core_service.controller;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.argThat;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.delete;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.put;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.moodit.core_service.dto.AnswerDTO;
import com.moodit.core_service.dto.AttemptSummaryDTO;
import com.moodit.core_service.dto.QuestionDTO;
import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.dto.QuizResultDTO;
import com.moodit.core_service.dto.ReviewAttemptDTO;
import com.moodit.core_service.dto.ReviewCodeQuestionDTO;
import com.moodit.core_service.exception.AttemptNotFoundException;
import com.moodit.core_service.exception.AttemptNotReviewableException;
import com.moodit.core_service.exception.ForbiddenException;
import com.moodit.core_service.exception.QuizNotFoundException;
import com.moodit.core_service.service.QuizService;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.security.autoconfigure.SecurityAutoConfiguration;
import org.springframework.boot.webmvc.test.autoconfigure.WebMvcTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;

/**
 * Contrat HTTP de {@link QuizController} hors soumission (couverte par QuizControllerSubmitTest) :
 * passation, édition, historique, révision et statut d'une tentative, mise à jour et suppression, tentatives
 * « à revoir » (GET /review-attempts) et relance de leur correction (POST …/regrade).
 */
@WebMvcTest(controllers = QuizController.class,
        excludeAutoConfiguration = SecurityAutoConfiguration.class)
class QuizControllerTest {

    private static final String EMAIL = "eva@test.ca";

    @Autowired private MockMvc mockMvc;

    @MockitoBean private com.moodit.core_service.service.QuizHarnessGuard harnessGuard;

    @MockitoBean private QuizService quizService;

    private static QuizDetailDTO detail(Boolean isCorrect) {
        return QuizDetailDTO.builder().id(4).title("Récursivité").isPublished(true)
                .questions(List.of(QuestionDTO.builder().id(10).qType("single_choice")
                        .answers(List.of(AnswerDTO.builder().id(1).content("oui").isCorrect(isCorrect).build()))
                        .build()))
                .build();
    }

    @Test
    @DisplayName("GET /quizzes/{id} → 200, passation SANS champ isCorrect dans le JSON")
    void passation_sansCorrection() throws Exception {
        when(quizService.getQuizDetail(4)).thenReturn(detail(null));

        mockMvc.perform(get("/api/quizzes/4"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.title").value("Récursivité"))
                .andExpect(jsonPath("$.questions[0].qType").value("single_choice"))
                .andExpect(jsonPath("$.questions[0].answers[0].content").value("oui"))
                .andExpect(jsonPath("$.questions[0].answers[0].isCorrect").doesNotExist())
                .andExpect(jsonPath("$.questions[0].testCases").doesNotExist());
    }

    @Test
    @DisplayName("GET /quizzes/{id} d'un quiz inexistant → 404")
    void passation_inexistant_404() throws Exception {
        when(quizService.getQuizDetail(99)).thenThrow(new QuizNotFoundException());

        mockMvc.perform(get("/api/quizzes/99"))
                .andExpect(status().isNotFound());
    }

    @Test
    @DisplayName("GET /quizzes/{id}/edit → 200 avec la correction")
    void edition_avecCorrection() throws Exception {
        when(quizService.getQuizForEdit(4)).thenReturn(detail(true));

        mockMvc.perform(get("/api/quizzes/4/edit"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.questions[0].answers[0].isCorrect").value(true));

        // Route d'édition → getQuizForEdit (avec correction), jamais la passation.
        verify(quizService).getQuizForEdit(4);
        verify(quizService, never()).getQuizDetail(any());
    }

    @Test
    @DisplayName("GET /quizzes/{id}/edit refusé par le service → 403")
    void edition_refusee_403() throws Exception {
        when(quizService.getQuizForEdit(4)).thenThrow(new ForbiddenException("Réservé aux enseignants"));

        mockMvc.perform(get("/api/quizzes/4/edit"))
                .andExpect(status().isForbidden())
                .andExpect(content().string("Réservé aux enseignants"));
    }

    @Test
    @DisplayName("GET /quizzes/{id}/attempts → historique de l'utilisateur du header")
    void historique() throws Exception {
        when(quizService.getMyAttempts(4, EMAIL)).thenReturn(List.of(
                AttemptSummaryDTO.builder().id(70).attemptNo(1).earned(3.5).max(5.0)
                        .submittedAt(Instant.parse("2026-09-02T08:30:00Z")).build()));

        mockMvc.perform(get("/api/quizzes/4/attempts").header("X-User-Email", EMAIL))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].id").value(70))
                .andExpect(jsonPath("$[0].earned").value(3.5))
                .andExpect(jsonPath("$[0].max").value(5.0));
    }

    @Test
    @DisplayName("GET /quizzes/{id}/attempts sans header X-User-Email → 400")
    void historique_sansEmail_400() throws Exception {
        mockMvc.perform(get("/api/quizzes/4/attempts"))
                .andExpect(status().isBadRequest());

        verifyNoInteractions(quizService);
    }

    @Test
    @DisplayName("GET /quizzes/{id}/attempts/{attemptId} → résultat corrigé de la tentative")
    void revision() throws Exception {
        when(quizService.getAttemptResult(70, EMAIL)).thenReturn(
                QuizResultDTO.builder().quizId(4).attemptId(70).attemptNo(1).earned(2.0).max(4.0)
                        .questions(List.of()).build());

        mockMvc.perform(get("/api/quizzes/4/attempts/70").header("X-User-Email", EMAIL))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.attemptId").value(70))
                .andExpect(jsonPath("$.earned").value(2.0));
    }

    @Test
    @DisplayName("Révision d'une tentative qui n'appartient pas à l'utilisateur → 404")
    void revision_tentativeDunAutre_404() throws Exception {
        when(quizService.getAttemptResult(71, EMAIL)).thenThrow(new AttemptNotFoundException());

        mockMvc.perform(get("/api/quizzes/4/attempts/71").header("X-User-Email", EMAIL))
                .andExpect(status().isNotFound());
    }

    @Test
    @DisplayName("GET /quizzes/{id}/attempts/{attemptId}/status → 200 {status}, quiz et tentative transmis")
    void attemptStatus_returnsStatus() throws Exception {
        when(quizService.getAttemptStatus(4, 70, EMAIL))
                .thenReturn(new com.moodit.core_service.dto.AttemptStatusDTO("pending"));

        mockMvc.perform(get("/api/quizzes/4/attempts/70/status").header("X-User-Email", EMAIL))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("pending"));
    }

    @Test
    @DisplayName("Statut d'une tentative absente, supprimée, d'un autre étudiant ou d'un autre quiz → 404")
    void attemptStatus_unknown_404() throws Exception {
        when(quizService.getAttemptStatus(4, 71, EMAIL)).thenThrow(new AttemptNotFoundException());

        mockMvc.perform(get("/api/quizzes/4/attempts/71/status").header("X-User-Email", EMAIL))
                .andExpect(status().isNotFound());
    }

    @Test
    @DisplayName("PUT /quizzes/{id} → 200 avec le quiz mis à jour, corps transmis au service")
    void miseAJour() throws Exception {
        when(quizService.updateQuiz(eq(4), any(QuizDetailDTO.class))).thenReturn(detail(true));

        mockMvc.perform(put("/api/quizzes/4")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"title\":\"Récursivité\",\"allowRetry\":true,\"questions\":[]}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.id").value(4));

        verify(quizService).updateQuiz(eq(4),
                argThat(dto -> "Récursivité".equals(dto.getTitle()) && Boolean.TRUE.equals(dto.getAllowRetry())));
    }

    @Test
    @DisplayName("PUT /quizzes/{id} : harnais vérifiés AVANT l'écriture ; cassé → 400, sonde impossible → 503")
    void miseAJour_harnaisVerifiesAvantLEcriture() throws Exception {
        String body = "{\"title\":\"Q\",\"isPublished\":true,\"questions\":[]}";
        doThrow(new com.moodit.core_service.exception.InvalidQuizException("Question 2 : cassé"))
                .when(harnessGuard).requirePublishable(eq(4), any(QuizDetailDTO.class), any());
        mockMvc.perform(put("/api/quizzes/4").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isBadRequest())
                .andExpect(content().string("Question 2 : cassé"));

        doThrow(new com.moodit.core_service.exception.HarnessCheckUnavailableException(
                com.moodit.core_service.exception.HarnessCheckUnavailableException.State.UNAVAILABLE))
                .when(harnessGuard).requirePublishable(eq(4), any(QuizDetailDTO.class), any());
        mockMvc.perform(put("/api/quizzes/4").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isServiceUnavailable())
                .andExpect(header().string("X-Harness-Check", "unavailable"))
                .andExpect(content().string(org.hamcrest.Matchers.containsString("sans le publier")));

        doThrow(new com.moodit.core_service.exception.HarnessCheckUnavailableException(
                com.moodit.core_service.exception.HarnessCheckUnavailableException.State.RUNNING))
                .when(harnessGuard).requirePublishable(eq(4), any(QuizDetailDTO.class), any());
        mockMvc.perform(put("/api/quizzes/4").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isServiceUnavailable())
                .andExpect(header().string("X-Harness-Check", "running"))
                .andExpect(content().string(org.hamcrest.Matchers.containsString("elle continue")));

        doThrow(new com.moodit.core_service.exception.HarnessCheckUnavailableException(
                com.moodit.core_service.exception.HarnessCheckUnavailableException.State.BUSY))
                .when(harnessGuard).requirePublishable(eq(4), any(QuizDetailDTO.class), any());
        mockMvc.perform(put("/api/quizzes/4").contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isServiceUnavailable())
                .andExpect(header().string("X-Harness-Check", "busy"))
                .andExpect(content().string(org.hamcrest.Matchers.containsString("Un autre enregistrement")));

        verify(quizService, never()).updateQuiz(any(), any());
    }

    @Test
    @DisplayName("DELETE /quizzes/{id} → 204")
    void suppression_204() throws Exception {
        mockMvc.perform(delete("/api/quizzes/4"))
                .andExpect(status().isNoContent());

        verify(quizService).deleteQuiz(4);
    }

    @Test
    @DisplayName("DELETE d'un quiz inexistant → 404")
    void suppression_inexistant_404() throws Exception {
        doThrow(new QuizNotFoundException()).when(quizService).deleteQuiz(99);

        mockMvc.perform(delete("/api/quizzes/99"))
                .andExpect(status().isNotFound());
    }

    // ── Tentatives à revoir (#116, S4) ──────────────────────────────────────────

    @Test
    @DisplayName("GET /quizzes/{id}/review-attempts → tentatives à revoir du quiz")
    void review_list() throws Exception {
        when(quizService.getAttemptsToReview(4)).thenReturn(List.of(new ReviewAttemptDTO(
                81, 2, "Éva Test", Instant.parse("2026-09-02T08:30:00Z"), 3, "cas : API absente",
                List.of(new ReviewCodeQuestionDTO(11, 2, "Écrire f", "python", "print(1)",
                        List.of(new ReviewCodeQuestionDTO.TestCase(90, "cas", 2)))))));

        mockMvc.perform(get("/api/quizzes/4/review-attempts"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].attemptId").value(81))
                .andExpect(jsonPath("$[0].attemptNo").value(2))
                .andExpect(jsonPath("$[0].studentName").value("Éva Test"))
                .andExpect(jsonPath("$[0].noVerdictFailures").value(3))
                .andExpect(jsonPath("$[0].reviewReason").value("cas : API absente"))
                .andExpect(jsonPath("$[0].codeQuestions[0].code").value("print(1)"))
                .andExpect(jsonPath("$[0].codeQuestions[0].testCases[0].testCaseId").value(90));
    }

    @Test
    @DisplayName("POST /quizzes/{id}/attempts/{attemptId}/manual-grade → 204, verdicts transmis ; 400 sans carte ; 409 pas à revoir")
    void review_manualGrade() throws Exception {
        mockMvc.perform(post("/api/quizzes/4/attempts/81/manual-grade")
                        .contentType("application/json").content("{\"verdicts\":{\"90\":true}}"))
                .andExpect(status().isNoContent());
        verify(quizService).gradeAttemptManually(4, 81, java.util.Map.of(90, true));

        mockMvc.perform(post("/api/quizzes/4/attempts/81/manual-grade")
                        .contentType("application/json").content("{}"))
                .andExpect(status().isBadRequest());

        doThrow(new AttemptNotReviewableException()).when(quizService)
                .gradeAttemptManually(4, 82, java.util.Map.of());
        mockMvc.perform(post("/api/quizzes/4/attempts/82/manual-grade")
                        .contentType("application/json").content("{\"verdicts\":{}}"))
                .andExpect(status().isConflict());
    }

    @Test
    @DisplayName("POST /quizzes/{id}/attempts/{attemptId}/regrade → 202, 404 hors du quiz, 409 pas à revoir")
    void review_regrade() throws Exception {
        mockMvc.perform(post("/api/quizzes/4/attempts/81/regrade"))
                .andExpect(status().isAccepted());
        verify(quizService).regradeAttempt(4, 81);

        doThrow(new AttemptNotFoundException()).when(quizService).regradeAttempt(5, 81);
        mockMvc.perform(post("/api/quizzes/5/attempts/81/regrade"))
                .andExpect(status().isNotFound());

        doThrow(new AttemptNotReviewableException()).when(quizService).regradeAttempt(4, 82);
        mockMvc.perform(post("/api/quizzes/4/attempts/82/regrade"))
                .andExpect(status().isConflict());
    }

    @Test
    @DisplayName("Historique : le statut d'une tentative à revoir est sérialisé, sa note est nulle")
    void history_reviewStatus() throws Exception {
        when(quizService.getMyAttempts(4, EMAIL)).thenReturn(List.of(
                AttemptSummaryDTO.builder().id(81).attemptNo(1).earned(null).max(5.0)
                        .status("review").build()));

        mockMvc.perform(get("/api/quizzes/4/attempts").header("X-User-Email", EMAIL))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].status").value("review"))
                .andExpect(jsonPath("$[0].earned").doesNotExist());
    }
}
