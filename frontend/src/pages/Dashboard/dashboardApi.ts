// Couche « API » du Dashboard, regroupée ici pour un seul point d'accès au backend
// (apiFetch) ; le Dashboard se contente d'orchestrer l'état autour. fetchLanguages
// (table Language) et evaluateCode (service d'exécution, conteneurs runner — #116)
// appellent le VRAI backend.
//
// Les fonctions encore en MOCK importent leurs données de `src/mocks/` : cette liste
// bouge à chaque branchement, elle n'est donc pas recopiée ici — suivre les imports.

import type { NewCourse } from '../../components/AddCoursePopup/types.ts';
import type { JoinSelection, NewProgram } from '../../components/AddSubscriptionPopup/types.ts';
import type { CourseUpdate } from '../../components/UpdateCoursePopup/types.ts';
import type { ProgramUpdate } from '../../components/UpdateProgramPopup/types.ts';
import type { RoleChange, User } from '../../components/RoleEditorPopup/types.ts';
import type { ItemChange } from '../../components/SectionEditorPopup/types.ts';
import {
  addDemoSessions,
  addDemoTask,
  deleteDemoSessions,
  deleteDemoTask,
  demoSchedule,
  demoCourseColors,
  demoTasks,
  setDemoCourseColor,
  updateDemoTask,
  updateDemoSessions,
} from '../../mocks/scheduleData.ts';
import {
  DEMO_STUDENT,
  demoAssignments,
  demoCourseStudents,
  demoStudentRows,
  demoTeams,
} from '../../mocks/assignmentsData.ts';
import type {
  AnswerResponse,
  ScheduleColor,
  ScheduleCourse,
  ScheduleSession,
  ScheduleSessionInput,
  ScheduleSessionScope,
  ScheduleTask,
  ScheduleTaskInput,
  Assignment,
  AssignmentDraft,
  AssignmentStudentRow,
  AssignmentTeam,
  AssignmentTeams,
  SubmissionGrade,
  ChannelMessage,
  DragItemResponse,
  Forum,
  ForumPost,
  ForumResponse,
  PostVoteUserDTO,
  QuestionResponse,
} from '../../types/domain.ts';
//import { normalizeCourseChannelsFromSources } from '../../components/CourseChannelList/courseChannelSources.ts';
import type {
  Course,
  CourseForumsResponse,
  ManagedEstablishment,
  McpResponse,
  McpResponseSummary,
  QuizDetailResponse,
  QuizResponse,
} from '../../types/domain.ts';
//import { getEstablishmentPrograms } from '../../mocks/subscriptionData.ts';
//import { getProgramRoles, getProgramUsers } from '../../mocks/roleData.ts';
//import { getDashboardPrograms } from './dashboardDataSource.ts';
import type { DemoProgram } from '../../mocks/dashboardData.ts';
import { type Language, type QuestionTypeOption, type Quiz } from '../../types/domain.ts';
import {
  type AttemptAccepted,
  type AttemptStatus,
  type AttemptSummary,
  type CodeEvaluationInput,
  type CodingTestResult,
  ExecutionBusyError,
  type QuizResult,
  type QuizSubmission,
  SubmissionInProgressError,
  SubmissionRejectedError,
  type RunCodeInput,
  type RunResult,
} from '../../components/MainPanel/QuizView/quizAttempt.ts';
import {
  QuizSaveRejectedError,
  type ReviewAttempt,
} from '../../components/QuizEditor/editorTypes.ts';
import { apiFetch } from '../../helpers/api.ts';
import type { JoinableCourse } from '../../components/JoinCoursesPopup/types.ts';
import type { Program as AddCourseProgram } from '../../components/AddCoursePopup/types.ts';
// Ré-exporté pour que le Dashboard n'ait pas à dépendre du dossier mock.
export type { DemoProgram };

// ── Programmes / cours (chargement) ────────────────────────────────────────────

/**
 * Récupérer la liste des programmes auxquels l'utilisateur est abonné. Les cours sont
 * chargés séparément (fetchCourses) à l'entrée dans un programme : on renvoie donc ici
 * les programmes SANS leurs cours.
 */
export async function fetchPrograms(): Promise<DemoProgram[]> {
  const userId = localStorage.getItem('moodit_user_id');
  const res = await apiFetch(`/api/users/${userId}/programs`);
  if (!res.ok) throw new Error('Échec chargement des programmes');
  const data = await res.json();
  return data.map((p: DemoProgram) => ({ ...p, courses: [] }));
}

/** Récupérer les cours d'un programme (avec leurs canaux/quiz/forums). */
export async function fetchCourses(programId: number): Promise<Course[]> {
  const userId = localStorage.getItem('moodit_user_id');

  const res = await apiFetch(`/api/users/${userId}/programs/${programId}/enrollments`);

  if (!res.ok) {
    throw new Error('Échec chargement des cours');
  }

  // L'endpoint renvoie chaque cours avec ses forums embarqués (un seul appel). Canaux
  // de discussion ('Discussion') et forums ('Thread') sont tous des Forum, distingués
  // par `fTypeName` → `fType` ; normalizeCourseChannelsFromSources les répartit ensuite
  // pour l'affichage ('Discussion' → canal texte, 'Thread' → forum).
  const courses: CourseForumsResponse[] = await res.json();

  return courses.map((course) => ({
    id: course.id,
    title: course.title,
    code: course.code,
    forums: (course.forums ?? []).map((f: ForumResponse) => ({
      id: f.id,
      title: f.title,
      position: f.position,
      fType: f.fTypeName,
    })),
    quizzes: (course.quizzes ?? []).map((q: QuizResponse) => ({
      id: q.id,
      title: q.title,
      position: q.position,
      isPublished: q.isPublished,
      isDaily: q.isDaily,
      createdAt: q.createdAt,
    })),
  }));
}

// ── Quiz (passation étudiant + éditeur enseignant) ─────────────────────────────

/** Normalise un détail de quiz renvoyé par le backend (QuizDetailDTO) vers le modèle. */
function toQuiz(data: QuizDetailResponse): Quiz {
  return {
    id: data.id,
    title: data.title,
    position: data.position,
    isPublished: data.isPublished,
    isDaily: data.isDaily,
    allowRetry: data.allowRetry,
    manualReview: data.manualReview,
    questions: (data.questions ?? []).map((q: QuestionResponse) => ({
      id: q.id,
      prompt: q.prompt,
      qType: q.qType,
      qTypeId: q.qTypeId,
      totalScore: q.totalScore,
      orderIndex: q.orderIndex,
      language: q.language,
      startCode: q.startCode,
      execTimeoutMs: q.execTimeoutMs,
      answers: q.answers?.map((a: AnswerResponse) => ({
        id: a.id,
        content: a.content,
        isCorrect: a.isCorrect,
      })),
      dragItems: q.dragItems?.map((d: DragItemResponse) => ({
        id: d.id,
        content: d.content,
        correctOrder: d.correctOrder,
        groupName: d.groupName,
      })),
      // Catégories (zones) d'une association : exposées même en passation (le mapping item→groupe
      // reste masqué). Fallback dérivé des items côté rendu si absent (anciens quiz / éditeur).
      groups: q.groups,
      // Harnais : présents seulement via /edit (éditeur) ; absents en passation étudiante.
      testCases: q.testCases,
    })),
  };
}

/** Normalise un quiz « méta seule » (QuizDTO) vers le modèle. */
function toQuizMeta(q: QuizResponse): Quiz {
  return {
    id: q.id,
    title: q.title,
    position: q.position,
    isPublished: q.isPublished,
    isDaily: q.isDaily,
    allowRetry: q.allowRetry,
    manualReview: q.manualReview,
    questionCount: q.questionCount,
    reviewAttemptCount: q.reviewAttemptCount,
  };
}

/**
 * Charger le détail d'un quiz (questions embarquées) pour la PASSATION côté étudiant.
 * Le backend n'inclut PAS la correction (isCorrect/correctOrder/groupName) sur cet
 * endpoint : impossible de tricher via l'onglet réseau.
 */
export async function fetchQuiz(quizId: number): Promise<Quiz> {
  const res = await apiFetch(`/api/quizzes/${quizId}`);
  if (!res.ok) throw new Error('Échec chargement du quiz');
  return toQuiz(await res.json());
}

/**
 * Charger le détail COMPLET d'un quiz pour l'ÉDITEUR enseignant : inclut la correction
 * (isCorrect/correctOrder/groupName). Réservé aux admins côté backend (403 sinon).
 */
export async function fetchQuizForEdit(quizId: number): Promise<Quiz> {
  const res = await apiFetch(`/api/quizzes/${quizId}/edit`);
  if (!res.ok) throw new Error('Échec chargement du quiz');
  return toQuiz(await res.json());
}

/**
 * Quiz d'un cours VISIBLES par l'étudiant : uniquement les PUBLIÉS (méta seules).
 * Sert à la sidebar / vue étudiant. Tri par `position` (backend).
 */
export async function fetchPublishedQuizzes(courseId: number): Promise<Quiz[]> {
  // Route « vue étudiant » : ne renvoie que les publiés, ouverte à tout membre.
  const res = await apiFetch(`/api/courses/${courseId}/quizzes`);
  if (!res.ok) throw new Error('Échec chargement des quiz publiés');
  const data: QuizResponse[] = await res.json();
  return data.map(toQuizMeta);
}

/**
 * TOUS les quiz d'un cours, BROUILLONS COMPRIS (méta seules). Réservé à
 * l'enseignant/admin (éditeur « Modifier les quiz »). Tri par `position` (backend).
 * Route DÉDIÉE `/manage` gatée par le permission-service (gestion de contenu).
 */
export async function fetchQuizzes(courseId: number): Promise<Quiz[]> {
  const res = await apiFetch(`/api/courses/${courseId}/quizzes/manage`);
  if (!res.ok) throw new Error('Échec chargement des quiz');
  const data: QuizResponse[] = await res.json();
  return data.map(toQuizMeta);
}

/**
 * Types de question disponibles (table Q_Type : id + name FR). Alimente le sélecteur
 * de type de l'éditeur de question.
 */
export async function fetchQuestionTypes(): Promise<QuestionTypeOption[]> {
  const res = await apiFetch('/api/question-types');
  if (!res.ok) throw new Error('Échec chargement des types de question');
  return await res.json();
}

/**
 * Langages d'exécution disponibles (table Language) : alimente le sélecteur de langage de
 * l'éditeur de code (templates de harnais / code de départ inclus).
 */
export async function fetchLanguages(): Promise<Language[]> {
  const res = await apiFetch('/api/languages');
  if (!res.ok) throw new Error('Échec chargement des langages');
  return await res.json();
}

/** Cause du 409 de core quand une correction de ce quiz est déjà en cours pour l'étudiant. */
const SUBMISSION_IN_PROGRESS_CAUSE = 'en_cours';
/**
 * Cause du 409 de core quand, sur un quiz AVEC reprise, l'enseignant relance la correction de la
 * tentative précédente (sans reprise, core répond « déjà soumis », en texte).
 */
const SUBMISSION_REGRADING_CAUSE = 'relance';
/**
 * Corps EXACT (texte brut) du 409 de core pour une tentative unique déjà consommée
 * (AlreadySubmittedException). Core émet d'autres 409 en texte (« Contrainte non respectée : … »,
 * conflit d'écriture) : eux restent des échecs ordinaires, à réessayer.
 */
const ALREADY_SUBMITTED_BODY = 'Quiz already submitted';

/**
 * Soumettre une tentative de façon ASYNCHRONE : le backend enregistre la tentative et répond
 * 202 + son id ({@link AttemptAccepted}) ; la correction du code tourne ensuite en tâche de fond.
 * Le résultat arrive par WebSocket (`quiz:attempt-graded` / `quiz:attempt-failed`) et se récupère
 * via {@link fetchAttemptResult}. 409 de core, corps JSON `{cause, message}` :
 * - « en_cours » (correction de ce quiz déjà en cours ; `attemptId` facultatif) →
 *   `SubmissionInProgressError` portant cet id : la vue rejoint l'attente ;
 * - « relance » (quiz AVEC reprise : l'enseignant relance la correction de la tentative
 *   précédente) → `SubmissionRejectedError` de raison `regrading` : refus temporaire, sans attente
 *   (l'id relancé est déjà connu, son verdict ne conclurait pas cet envoi) ;
 * - texte EXACT `Quiz already submitted` (tentative unique déjà consommée — y compris pendant une
 *   relance, sur un quiz sans reprise) → `SubmissionRejectedError` de raison `alreadySubmitted` :
 *   refus définitif, la vue rouvre le résumé ;
 * - tout autre 409 (autre texte, ex. « Contrainte non respectée : … » ; JSON d'une autre cause
 *   ou non objet ; corps vide) → échec ordinaire, avec « Réessayer ».
 * 400 (réponse refusée, code trop long) → `SubmissionRejectedError` portant le message de core ;
 * 413 (corps au-delà de la limite du gateway) → `SubmissionRejectedError` de raison `tooLarge`.
 * Les raisons `tooLarge`, `regrading` et `alreadySubmitted` prennent leur texte dans les libellés
 * de la vue.
 */
export async function submitQuiz(submission: QuizSubmission): Promise<AttemptAccepted> {
  const res = await apiFetch(`/api/quizzes/${submission.quizId}/submissions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(submission),
  });
  if (res.status === 413) throw new SubmissionRejectedError('', 'tooLarge');
  if (res.status === 409) {
    // Trois 409 reconnus (cf. JSDoc) : deux en JSON (cause), « déjà soumis » par son texte EXACT.
    // Tout autre corps ne vaut ni « en cours » (une longue attente pour rien), ni « relance », ni
    // « déjà soumis » (un conflit de contrainte se réessaie) : échec ordinaire.
    const body = (await res.text().catch(() => '')).trim();
    let parsed: { cause?: unknown; attemptId?: unknown } | null;
    try {
      parsed = JSON.parse(body) as { cause?: unknown; attemptId?: unknown } | null;
    } catch {
      parsed = null;
    }
    const cause = parsed?.cause;
    if (cause === SUBMISSION_IN_PROGRESS_CAUSE) {
      // Id de la tentative en correction (facultatif) : l'attente la reconnaît alors à coup sûr.
      const id = parsed?.attemptId;
      throw new SubmissionInProgressError(typeof id === 'number' ? id : undefined);
    }
    if (cause === SUBMISSION_REGRADING_CAUSE) throw new SubmissionRejectedError('', 'regrading');
    if (body === ALREADY_SUBMITTED_BODY) throw new SubmissionRejectedError('', 'alreadySubmitted');
    throw new Error('Échec de la soumission du quiz');
  }
  if (res.status === 400) {
    // Refus métier de core : texte brut, en français, qui dit quoi corriger. Un corps JSON est
    // une erreur générique de Spring (anglais, technique) : message vide, l'écran affiche le sien.
    const body = (await res.text().catch(() => '')).trim();
    throw new SubmissionRejectedError(body.startsWith('{') ? '' : body);
  }
  if (!res.ok) throw new Error('Échec de la soumission du quiz');
  return await res.json();
}

/**
 * Historique des tentatives de l'utilisateur sur un quiz (réhydratation + reprise).
 * Liste vide = pas encore tenté.
 */
export async function fetchQuizAttempts(quizId: number): Promise<AttemptSummary[]> {
  const res = await apiFetch(`/api/quizzes/${quizId}/attempts`);
  if (!res.ok) throw new Error('Échec chargement des tentatives');
  return await res.json();
}

/**
 * Tentatives « à revoir » d'un quiz (enseignant, #116) : correction automatique en échec, gardées
 * par core pour l'enseignant — relance en échec, ou plafond d'échecs sans verdict atteint (règle
 * complète : REVIEW_REASON, QuizView/quizAttempt.ts).
 */
export async function fetchReviewAttempts(quizId: number): Promise<ReviewAttempt[]> {
  const res = await apiFetch(`/api/quizzes/${quizId}/review-attempts`);
  if (!res.ok) throw new Error('Échec chargement des tentatives à revoir');
  return await res.json();
}

/**
 * Relance la correction d'une tentative « à revoir » (enseignant, #116) : 202, le résultat part à
 * l'étudiant par WebSocket comme pour une soumission.
 */
export async function regradeAttempt(quizId: number, attemptId: number): Promise<void> {
  const res = await apiFetch(`/api/quizzes/${quizId}/attempts/${attemptId}/regrade`, {
    method: 'POST',
  });
  if (!res.ok) throw new Error('Échec de la relance de la correction');
}

/**
 * Note à la main une tentative « à revoir » (enseignant, #116) : verdict par cas de test des
 * questions Code ; la tentative est corrigée et l'étudiant reçoit son résultat.
 */
export async function manualGradeAttempt(
  quizId: number,
  attemptId: number,
  verdicts: Record<number, boolean>,
): Promise<void> {
  const res = await apiFetch(`/api/quizzes/${quizId}/attempts/${attemptId}/manual-grade`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ verdicts }),
  });
  if (!res.ok) throw new Error('Échec de la notation manuelle');
}

/**
 * Statut d'une tentative de l'étudiant (attente de sa correction) : `pending`, `done`, `review`,
 * ou `gone` sur un 404 (tentative absente : correction en échec, tentative supprimée).
 */
export async function fetchAttemptStatus(quizId: number, attemptId: number): Promise<AttemptStatus> {
  const res = await apiFetch(`/api/quizzes/${quizId}/attempts/${attemptId}/status`);
  if (res.status === 404) return 'gone';
  if (!res.ok) throw new Error('Échec lecture du statut de la tentative');
  const body = (await res.json()) as { status?: unknown };
  if (body.status === 'pending' || body.status === 'done' || body.status === 'review') {
    return body.status;
  }
  throw new Error('Statut de tentative inconnu');
}

/** Détail corrigé d'une tentative donnée (révision d'une tentative passée). */
export async function fetchAttemptResult(quizId: number, attemptId: number): Promise<QuizResult> {
  const res = await apiFetch(`/api/quizzes/${quizId}/attempts/${attemptId}`);
  if (!res.ok) throw new Error('Échec chargement de la tentative');
  return await res.json();
}

/**
 * Évalue une question Code : le service d'exécution exécute `code + harnais` dans un conteneur
 * runner jetable (isolé, pas de réseau, limité) et renvoie le verdict par harnais. Sert au
 * bouton « Tester » de l'éditeur (sans persistance). 429 (trop d'exécutions) → `ExecutionBusyError`.
 */
export async function evaluateCode(input: CodeEvaluationInput): Promise<CodingTestResult[]> {
  // Le service d'exécution exécute code + harnais (compilés : runner de notation dédié) et renvoie
  // le verdict par harnais. timeoutMs : temps limite choisi par le prof (absent → défaut sandbox).
  const body = {
    language: input.language,
    code: input.code,
    timeoutMs: input.execTimeoutMs,
    // Code de départ : execution-service ne refuse pas comme « Nom réservé » un nom qu'il déclare.
    // Il ne sert qu'en Python/JS/TS/Bash ; Java, C, C++ et Go refusent quel que soit ce code ;
    // PHP, Rust et C# n'ont pas ce refus.
    startCode: input.startCode,
    testCases: input.testCases.map((t) => ({
      name: t.name,
      harnessCode: t.harnessCode,
      weight: t.weight,
    })),
  };
  const res = await apiFetch('/exec/evaluate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (res.status === 429) throw new ExecutionBusyError();
  if (!res.ok) throw new Error("Échec de l'évaluation du code");
  return await res.json();
}

/**
 * Exécute un code TEL QUEL (sans harnais) dans le sandbox et renvoie sa sortie brute
 * (stdout/stderr/exit). Sert au bouton « play » des éditeurs de code (étudiant + onglet « Tester »).
 * 429 (trop d'exécutions) → `ExecutionBusyError`.
 */
export async function runCode(input: RunCodeInput): Promise<RunResult> {
  const res = await apiFetch('/exec/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ language: input.language, code: input.code }),
  });
  if (res.status === 429) throw new ExecutionBusyError();
  if (!res.ok) throw new Error("Échec de l'exécution du code");
  return await res.json();
}

// ── Quiz (édition enseignant — écriture) ───────────────────────────────────────
// Les questions sont éditées EN MÉMOIRE dans l'éditeur et persistées en un seul appel
// (create/update du quiz), pas une requête par question. Le backend assigne les ids : il
// réutilise ceux qu'il connaît (mise à jour) et ignore les ids temporaires négatifs de l'éditeur.
// Les harnais de code partent avec leur question et sont enregistrés (table Test_Case).

/** En-tête du 503 de core quand les harnais d'un quiz publié n'ont pas pu être vérifiés (#116). */
const HARNESS_CHECK_HEADER = 'X-Harness-Check';

/**
 * Refus métier d'un enregistrement de quiz (400, texte brut en français de core ; 413, corps
 * trop gros pour le gateway ; 503 marqué de core, harnais non vérifiables) →
 * `QuizSaveRejectedError` ; `null` sinon. Un corps JSON est une erreur générique de Spring
 * (anglais, technique) et un corps vide ou illisible ne dit rien : l'éditeur garde alors son
 * message générique.
 */
async function quizSaveRejection(res: Response): Promise<QuizSaveRejectedError | null> {
  // 413 : le quiz entier dépasse la limite de corps du gateway — « Réessayez » renverrait le
  // même quiz, refusé à chaque fois.
  if (res.status === 413) return new QuizSaveRejectedError('', 'tooLarge');
  // 503 de core marqué : harnais non vérifiables pour l'instant (#116). Un autre 503 (gateway,
  // service tombé) reste générique.
  // « running » : la vérification continue côté serveur, un nouvel essai reprend où elle en est.
  if (res.status === 503) {
    const check = res.headers?.get(HARNESS_CHECK_HEADER);
    if (check === 'unavailable') return new QuizSaveRejectedError('', 'checkUnavailable');
    if (check === 'running') return new QuizSaveRejectedError('', 'checkRunning');
    // « busy » : rien n'est lancé pour cet enregistrement, un autre du même compte attend déjà.
    if (check === 'busy') return new QuizSaveRejectedError('', 'checkBusy');
  }
  if (res.status !== 400) return null;
  const body = (await res.text().catch(() => '')).trim();
  return body && !body.startsWith('{') ? new QuizSaveRejectedError(body) : null;
}

/**
 * Créer un quiz COMPLET (méta + questions) dans un cours ; renvoie le quiz persisté
 * (ids serveur, questions comprises).
 */
export async function createQuiz(courseId: number, quiz: Quiz): Promise<Quiz> {
  const res = await apiFetch(`/api/courses/${courseId}/quizzes`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(quiz),
  });
  if (!res.ok) throw (await quizSaveRejection(res)) ?? new Error('Échec création du quiz');
  return toQuiz(await res.json());
}

/**
 * Mettre à jour un quiz COMPLET (méta + questions) en un appel ; renvoie le quiz
 * persisté (ids des nouvelles questions réconciliés).
 */
export async function updateQuiz(quizId: number, quiz: Quiz): Promise<Quiz> {
  const res = await apiFetch(`/api/quizzes/${quizId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(quiz),
  });
  if (!res.ok) throw (await quizSaveRejection(res)) ?? new Error('Échec modification du quiz');
  return toQuiz(await res.json());
}

/** Supprimer un quiz et tout son contenu (questions/réponses) en cascade. */
export async function deleteQuiz(quizId: number): Promise<void> {
  const res = await apiFetch(`/api/quizzes/${quizId}`, { method: 'DELETE' });
  if (!res.ok) throw new Error('Échec suppression du quiz');
}

/** Réordonner les quiz d'un cours (ids dans le nouvel ordre). */
export async function reorderQuizzes(courseId: number, quizIds: number[]): Promise<void> {
  const res = await apiFetch(`/api/courses/${courseId}/quizzes/reorder`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(quizIds),
  });
  if (!res.ok) throw new Error('Échec réordre des quiz');
}

/**
 * Charger les données du gestionnaire de rôles d'un programme : la liste des rôles
 * attribuables ET la liste des membres avec le rôle de chacun. Alimente le RoleEditorPopup.
 */
export async function fetchProgramRoles(programId: number) {
  const [rolesRes, usersRes] = await Promise.all([
    // scope=program → seuls les rôles attribuables dans un programme (pas Gardien).
    apiFetch('/api/roles?scope=program'),
    apiFetch(`/api/programs/${programId}/users`),
  ]);

  if (!rolesRes.ok || !usersRes.ok) {
    throw new Error('fetch roles failed');
  }

  const users = (await usersRes.json()).map((u: User) => ({
    ...u,
    role_ids: u.roles ?? [],
  }));

  return {
    roles: await rolesRes.json(),
    users: users,
  };
}

/**
 * Charger les données du gestionnaire des ADMINISTRATEURS (rôles globaux, plateforme) : les
 * rôles attribuables globalement (Administrateur, Gardien) ET tous les utilisateurs
 * avec leurs rôles globaux (User_Role). Alimente le popup accessible depuis le profil.
 */
export async function fetchGlobalRoles() {
  const [rolesRes, usersRes] = await Promise.all([
    apiFetch('/api/roles?scope=global'),
    apiFetch('/api/roles/global/users'),
  ]);

  if (!rolesRes.ok || !usersRes.ok) {
    throw new Error('fetch global roles failed');
  }

  const users = (await usersRes.json()).map((u: User) => ({
    ...u,
    role_ids: u.roles ?? [],
  }));

  return {
    roles: await rolesRes.json(),
    users: users,
  };
}

/** Une entrée du journal d'audit (actions de gestion), telle qu'exposée par le core. */
export interface AuditLogEntry {
  id: number;
  createdAt: string;
  actorEmail: string | null;
  action: string;
  entityType: string;
  entityId: number | null;
  summary: string;
  details: string | null;
}

/** Critères d'une page du journal (pagination par curseur + recherche/filtre côté serveur). */
export interface AuditLogQuery {
  /** Curseur : ne renvoyer que les entrées d'id inférieur (page suivante). Absent = 1re page. */
  beforeId?: number | null;
  /** Recherche plein-texte (résumé, auteur, action, type, contexte) — appliquée côté base. */
  q?: string;
  /** Filtre par type d'entité (code backend, ex. 'COURSE'). */
  type?: string | null;
  /** Taille de page. */
  limit?: number;
}

/**
 * Journal d'audit — une PAGE d'actions de gestion (les plus récentes d'abord). Pagination par
 * curseur, recherche et filtre appliqués CÔTÉ SERVEUR. Réservé au Gardien (autorisation
 * permission-service ; 403 sinon).
 */
export async function fetchAuditLogs(query: AuditLogQuery = {}): Promise<AuditLogEntry[]> {
  const params = new URLSearchParams();
  params.set('limit', String(query.limit ?? 30));
  if (query.beforeId != null) params.set('beforeId', String(query.beforeId));
  const q = query.q?.trim();
  if (q) params.set('q', q);
  if (query.type) params.set('type', query.type);
  const res = await apiFetch(`/api/audit-logs?${params.toString()}`);
  if (!res.ok) {
    throw new Error('fetch audit logs failed');
  }
  return res.json();
}

/**
 * Candidats paginés à l'attribution d'un rôle GLOBAL (utilisateurs n'ayant pas `roleId`),
 * filtrés côté serveur par `search`. Alimente le sélecteur d'ajout du popup admins (infinite
 * scroll + recherche BD). Renvoie une page de `size` utilisateurs au plus.
 */
export async function fetchGlobalRoleCandidates(
  roleId: number,
  search: string,
  page: number,
  size: number
): Promise<User[]> {
  const params = new URLSearchParams({
    roleId: String(roleId),
    search,
    page: String(page),
    size: String(size),
  });
  const res = await apiFetch(`/api/roles/global/candidates?${params.toString()}`);
  if (!res.ok) throw new Error('Échec chargement des candidats');
  return (await res.json()).map((u: User) => ({ ...u, role_ids: u.roles ?? [] }));
}

/**
 * Candidats paginés à l'attribution d'un rôle DANS un programme : MEMBRES du programme
 * (User_Program) n'ayant pas `roleId`, filtrés côté serveur par `search`. Alimente le sélecteur
 * d'ajout du popup « Gérer les rôles » (infinite scroll + recherche BD).
 */
export async function fetchProgramRoleCandidates(
  programId: number,
  roleId: number,
  search: string,
  page: number,
  size: number
): Promise<User[]> {
  const params = new URLSearchParams({
    roleId: String(roleId),
    search,
    page: String(page),
    size: String(size),
  });
  const res = await apiFetch(
    `/api/programs/${programId}/role-candidates?${params.toString()}`
  );
  if (!res.ok) throw new Error('Échec chargement des candidats');
  return (await res.json()).map((u: User) => ({ ...u, role_ids: u.roles ?? [] }));
}

/**
 * Assigner ou retirer un rôle GLOBAL (plateforme) à un utilisateur (User_Role). Le popup gère
 * l'optimisme + rollback ; on ne fait que persister. Enforcement front (le backend n'y re-vérifie
 * pas les droits de l'appelant).
 */
export async function changeGlobalRole(change: RoleChange): Promise<void> {
  const res = await apiFetch(`/api/roles/global/change`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(change),
  });

  if (!res.ok) {
    throw new Error('Échec assignation de rôle global');
  }
}

// ── Établissements / catalogue (AddSubscriptionPopup) ──────────────────────────

/**
 * Lister les établissements dans lesquels l'utilisateur peut CRÉER un programme
 * (1re étape du AddSubscriptionPopup en mode création).
 */
export async function fetchEstablishmentsForCreate() {
  const res = await apiFetch('/api/establishments');
  if (!res.ok) throw new Error('Échec chargement des établissements');
  return res.json();
}

/**
 * Lister les établissements dont l'utilisateur peut REJOINDRE des programmes existants
 * (1re étape du AddSubscriptionPopup en mode adhésion).
 */
export async function fetchEstablishmentsForJoin() {
  const res = await apiFetch('/api/establishments');

  if (!res.ok) {
    throw new Error('Échec chargement des établissements (adhésion)');
  }

  return await res.json();
}

/**
 * Lister TOUS les établissements pour le gestionnaire des établissements (gardien) : id, nom,
 * domaine courriel, nombre de programmes. Réutilise GET /api/establishments.
 */
export async function fetchEstablishments(): Promise<ManagedEstablishment[]> {
  const res = await apiFetch('/api/establishments');
  if (!res.ok) throw new Error('Échec chargement des établissements');
  return res.json();
}

/**
 * Sentinelle levée quand le domaine courriel est déjà pris (409 : contrainte UNIQUE côté BD).
 * Le popup l'intercepte pour afficher un message inline plutôt qu'une erreur générique.
 */
export const DUPLICATE_DOMAIN = 'duplicate-domain';

/** Créer un établissement (gardien). Renvoie l'établissement persisté. */
export async function createEstablishment(
  name: string,
  domainEmail: string
): Promise<ManagedEstablishment> {
  const res = await apiFetch('/api/establishments', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, domainEmail }),
  });
  if (res.status === 409) throw new Error(DUPLICATE_DOMAIN);
  if (!res.ok) throw new Error("Échec de la création de l'établissement");
  return res.json();
}

/** Modifier un établissement (gardien). Renvoie l'établissement à jour. */
export async function updateEstablishment(
  establishmentId: number,
  update: { name?: string; domainEmail?: string }
): Promise<ManagedEstablishment> {
  const res = await apiFetch(`/api/establishments/${establishmentId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
  if (res.status === 409) throw new Error(DUPLICATE_DOMAIN);
  if (!res.ok) throw new Error("Échec de la modification de l'établissement");
  return res.json();
}

/**
 * Supprimer un établissement (gardien). DESTRUCTIF : supprime en cascade ses programmes
 * (et leurs cours/membres) côté BD. À confirmer avant appel.
 */
export async function deleteEstablishment(establishmentId: number): Promise<void> {
  const res = await apiFetch(`/api/establishments/${establishmentId}`, { method: 'DELETE' });
  if (!res.ok) throw new Error("Échec de la suppression de l'établissement");
}

/**
 * Lister le catalogue des programmes existants d'un établissement pour que l'utilisateur
 * choisisse ceux qu'il veut rejoindre.
 */
export async function fetchEstablishmentPrograms(establishmentId: number) {
  const res = await apiFetch(`/api/establishments/${establishmentId}/programs`);

  if (!res.ok) {
    throw new Error('Échec chargement des programmes de l’établissement');
  }

  return await res.json();
}

/**
 * Programmes d'un établissement dans lesquels l'utilisateur peut AJOUTER un cours : ceux où il est
 * Administrateur/Enseignant (User_Program_Role) ; un admin global / gardien les voit tous. Alimente
 * le popup « Créer un cours » (la liste dépend de l'établissement choisi).
 */
export async function fetchManageableProgramsInEstablishment(
  establishmentId: number
): Promise<AddCourseProgram[]> {
  const res = await apiFetch(`/api/establishments/${establishmentId}/manageable-programs`);
  if (!res.ok) throw new Error('Échec chargement des programmes gérables');
  return await res.json();
}

/**
 * Lister les cours rejoignables d'un programme.
 * Alimente le JoinCoursesPopup (menu contextuel d'un programme).
 */
export async function fetchProgramCourses(programId: number): Promise<JoinableCourse[]> {
  const res = await apiFetch(`/api/programs/${programId}/courses`);

  if (!res.ok) {
    throw new Error('Échec chargement des cours du programme');
  }

  const data = await res.json();

  return data.courses.map((course: JoinableCourse) => ({
    id: course.id,
    code: course.code ?? '',
    title: course.title ?? '',
  }));
}

/**
 * Programmes auxquels le cours est rattaché (GET /api/courses/{id} → programIds). Sert à
 * pré-remplir TOUS les programmes du popup « Modifier le cours », y compris ceux que
 * l'utilisateur ne suit pas (sinon l'enregistrement les retirerait sans le dire).
 */
export async function fetchCourseProgramIds(courseId: number): Promise<number[]> {
  const res = await apiFetch(`/api/courses/${courseId}`);
  if (!res.ok) throw new Error('Échec chargement des programmes du cours');
  const data = (await res.json()) as { programIds?: number[] | null };
  return Array.isArray(data.programIds) ? data.programIds : [];
}

/**
 * Lister les ids des cours d'un programme auxquels l'utilisateur est DÉJÀ inscrit. Sert à
 * pré-cocher le JoinCoursesPopup, indépendamment de l'état (lazy-loaded) du Dashboard.
 */
export async function fetchJoinedCourseIds(programId: number): Promise<number[]> {
  const userId = localStorage.getItem('moodit_user_id');

  const res = await apiFetch(`/api/users/${userId}/programs/${programId}/enrollments`);

  if (!res.ok) throw new Error('Échec chargement des inscriptions');

  const data: Course[] = await res.json();

  return data.map((course) => course.id);
}

/**
 * Historique des analyses MCP d'un cours : RÉSUMÉS (sans contenu), tri récent → ancien.
 * Tout est renvoyé d'un coup. Le détail est chargé à la demande via fetchCourseAnalysis(id).
 */
export async function fetchCourseAnalyses(courseId: number): Promise<McpResponseSummary[]> {
  const res = await apiFetch(`/mcp/courses/${courseId}/analyses`);
  if (!res.ok) throw new Error('Échec chargement de l’historique des analyses');
  return res.json();
}

/**
 * Détail complet d'une analyse MCP (table MCP_Response, avec `content`), chargé au clic
 * sur une entrée de l'historique.
 */
export async function fetchCourseAnalysis(id: number): Promise<McpResponse> {
  const res = await apiFetch(`/mcp/analyses/${id}`);
  if (!res.ok) throw new Error('Échec chargement du détail de l’analyse');
  return res.json();
}

/**
 * L'utilisateur courant a-t-il une analyse MCP EN COURS pour ce cours ? Réhydrate l'état
 * « en cours » du popup (survit à un rechargement). Le lien (cours, utilisateur) est
 * résolu côté serveur à partir du JWT (header X-User-Email).
 */
export async function fetchPendingAnalysis(courseId: number): Promise<boolean> {
  const res = await apiFetch(`/mcp/courses/${courseId}/pending`);
  if (!res.ok) throw new Error('Échec chargement du statut de l’analyse');
  return res.json();
}

// ── Programmes / cours (écriture) ──────────────────────────────────────────────

/**
 * Créer un cours (titre, code) et le rattacher aux programmes choisis (`programIds`).
 * Renvoie le cours persisté (id attribué par le serveur) pour que le Dashboard l'insère.
 */
export async function createCourse(course: NewCourse): Promise<Course> {
  const res = await apiFetch('/api/programs/courses', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(course),
  });
  if (!res.ok) throw new Error('Échec création du cours');
  const data = await res.json();
  return {
    ...data,
    quizzes: [],
    // Un cours neuf a déjà son canal « Annonces » (créé avec lui) : on le charge pour que le
    // créateur le voie tout de suite. Best-effort : sans lui, il apparaît au prochain chargement.
    forums: await fetchCourseForums(data.id).catch(() => []),
  };
}

/** Forums d'un cours (canaux, forums, annonces), au format du modèle. */
async function fetchCourseForums(courseId: number): Promise<Forum[]> {
  const res = await apiFetch(`/api/courses/${courseId}/forums`);
  if (!res.ok) throw new Error('Échec chargement des forums du cours');
  const forums: ForumResponse[] = await res.json();
  return forums.map((f) => ({ id: f.id, title: f.title, position: f.position, fType: f.fTypeName }));
}

/**
 * Créer un nouveau programme. Le serveur y abonne le créateur dans la MÊME transaction (identité
 * lue dans le token) : une seule requête, et un échec n'en laisse aucune trace (avant, une
 * seconde requête d'abonnement pouvait échouer après la création, #117). Renvoie le programme
 * persisté (id attribué par le serveur) pour l'ajouter à la liste.
 */
export async function createProgram(program: NewProgram): Promise<DemoProgram> {
  const res = await apiFetch('/api/establishments/programs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(program),
  });
  if (!res.ok) throw new Error('Échec création du programme');
  const data = await res.json();
  return { ...data, courses: [] };
}

/**
 * Abonner l'utilisateur aux programmes sélectionnés du catalogue. Renvoie les programmes
 * ajoutés ; le Dashboard les dédoublonne contre sa liste avant insertion. `userId` = utilisateur
 * courant (contexte), et non `localStorage`, où il peut manquer : on enverrait alors `id: 0`,
 * refusé en 403 par la règle « soi-même seulement ».
 */
export async function joinPrograms(selection: JoinSelection, userId: number): Promise<DemoProgram[]> {
  const res = await apiFetch(`/api/programs/users`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      id: userId,
      programIds: selection.programIds,
      establishmentId: selection.establishmentId,
    }),
  });

  if (!res.ok) {
    throw new Error('Échec adhésion aux programmes');
  }

  // Le POST synchronise les adhésions (ajout + désabonnement) et renvoie 201 sans corps :
  // on recharge la liste COMPLÈTE à jour pour que le Dashboard la réconcilie (ajouts ET
  // retraits).
  return await fetchPrograms();
}

/**
 * Mettre à jour un cours (code, titre) et, le cas échéant, son rattachement aux
 * programmes (relation many-to-many program_course).
 */
export async function updateCourse(courseId: number, update: CourseUpdate): Promise<void> {
  const res = await apiFetch(`/api/courses/${courseId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
  if (!res.ok) throw new Error('Échec modification du cours');
}

/** Mettre à jour les champs d'un programme : nom, code, cohorte, couleur. */
export async function updateProgram(programId: number, update: ProgramUpdate): Promise<void> {
  const res = await apiFetch(`/api/programs/${programId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
  if (!res.ok) throw new Error('Échec modification du programme');
}

/** Désabonner l'utilisateur d'un programme (le retirer de sa liste). */
export async function leaveProgram(programId: number): Promise<void> {
  const userId = localStorage.getItem('moodit_user_id');
  const res = await apiFetch(`/api/programs/${programId}/users/${userId}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error('Échec quitter le programme');
}

/**
 * Supprimer un programme (admin) — le retire pour TOUS ses abonnés (cascade BD :
 * abonnements, liens cours, rôles ; les cours partagés restent). Le backend diffuse
 * `program:deleted` sur la room de chaque abonné.
 */
export async function deleteProgram(programId: number): Promise<void> {
  const res = await apiFetch(`/api/programs/${programId}`, { method: 'DELETE' });
  if (!res.ok) throw new Error('Échec suppression du programme');
}

/** Retirer l'utilisateur d'un cours (le retirer de sa liste de cours). */
export async function leaveCourse(courseId: number): Promise<void> {
  const userId = localStorage.getItem('moodit_user_id');
  const res = await apiFetch(`/api/courses/${courseId}/users/${userId}`, {
    method: 'DELETE',
  });
  if (!res.ok) throw new Error('Échec quitter le cours');
}

/**
 * Supprimer un cours (admin) — le retire pour TOUS ses programmes (cascade BD : sections,
 * quiz, forums, inscriptions). Le backend diffuse `course:deleted` sur chaque programme.
 */
export async function deleteCourse(courseId: number): Promise<void> {
  const res = await apiFetch(`/api/courses/${courseId}`, { method: 'DELETE' });
  if (!res.ok) throw new Error('Échec suppression du cours');
}

/**
 * Déclenche une analyse MCP d'un cours (« Analyser mon cours »). ASYNCHRONE : le serveur
 * ACCEPTE le job (202, sans corps) et marque (cours, user) « en cours » ; il ne renvoie
 * PAS le résultat. Celui-ci arrive plus tard par WebSocket (mcp:analysis-created /
 * mcp:analysis-failed, cf. subscribeCompletion dans Dashboard). 409 si déjà en cours.
 */
export async function requestCourseAnalysis(courseId: number): Promise<void> {
  const res = await apiFetch(`/mcp/courses/${courseId}/analyses`, { method: 'POST' });
  if (!res.ok) throw new Error('Échec du déclenchement de l’analyse');
  // 202 sans corps : rien à lire, le résultat viendra par WebSocket.
}

/**
 * Inscrire l'utilisateur aux cours choisis d'un programme. Renvoie les cours rejoints
 * (forme `Course`, sans canaux) pour que le Dashboard les fusionne dans le programme.
 * `courseIds` ⊆ des ids renvoyés par fetchProgramCourses(programId).
 */
export async function joinCourses(programId: number, courseIds: number[]): Promise<Course[]> {
  const userId = localStorage.getItem('moodit_user_id');
  const response = await apiFetch('/api/courses/users', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      id: Number(userId),
      courseIds,
      programId,
    }),
  });

  if (!response.ok) {
    throw new Error('Failed to join courses');
  }

  const joinedCourses: Course[] = await response.json();

  return joinedCourses.map((course) => ({
    id: course.id,
    code: course.code,
    title: course.title,
    quizzes: [],
    forums: [],
  }));
}

/**
 * Persiste une modification de structure d'un cours (canal 'text' / forum) : ajout,
 * renommage, suppression ou réordonnancement. `change` décrit l'opération. Endpoint DÉDIÉ
 * `/sections` (distinct de PATCH /courses/{id} qui édite titre/code). Renvoie le changement
 * APPLIQUÉ — pour un `create`, avec l'id RÉEL du forum (réconciliation de l'optimiste). Le
 * backend diffuse `section:changed` en WS. (Les quiz passent par leurs propres handlers.)
 */
export async function changeSection(
  courseId: number,
  sectionType: string,
  change: ItemChange
): Promise<ItemChange> {
  const res = await apiFetch(`/api/courses/${courseId}/sections`, {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      sectionType,
      change,
    }),
  });

  if (!res.ok) {
    throw new Error('Échec modification de section');
  }
  return (await res.json()) as ItemChange;
}

/**
 * Attribuer ou retirer un rôle à un membre DANS un programme (INSERT/DELETE User_Program_Role).
 * Le RoleEditorPopup gère l'optimisme + rollback ; on ne fait que persister. Le popup ignore
 * le programme : le Dashboard fournit le `programId` (les rôles sont scopés au programme).
 */
export async function changeRole(programId: number, change: RoleChange): Promise<void> {
  const res = await apiFetch(`/api/roles/change`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ ...change, programId }),
  });

  if (!res.ok) {
    throw new Error('Échec assignation de rôle');
  }
}

// ── Chat ('Discussion') ────────────────────────────────────────────────────────

/**
 * Charger une PAGE de messages d'un canal (infinite scroll « plus ancien »). `before` = id du
 * plus ancien message déjà chargé (absent = page la plus récente) ; `limit` = taille de page.
 * Le backend renvoie du plus récent au plus ancien ; le hook re-trie chronologiquement.
 */
export async function fetchMessages(
  channelId: number,
  before?: number,
  limit = 30
): Promise<ChannelMessage[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (before != null) params.set('before', String(before));
  const res = await apiFetch(`/api/forums/${channelId}/messages?${params.toString()}`);

  if (!res.ok) {
    throw new Error('Échec chargement des messages');
  }

  return res.json();
}

/**
 * Publier un message dans le canal `channelId` (réponse à un autre si `parentId`). Renvoie
 * le message persisté (id réel) en conservant le `clientMessageId`, pour réconcilier
 * l'affichage optimiste et dédupliquer l'écho reçu par WebSocket.
 */
export async function sendMessage(
  channelId: number,
  content: string,
  parentId: number | null,
  clientMessageId: string
): Promise<ChannelMessage> {
  const res = await apiFetch('/api/forums/messages', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      forumId: channelId,
      parentPostId: parentId,
      content,
      clientMessageId,
    }),
  });

  if (!res.ok) {
    throw new Error("Échec de l'envoi du message");
  }

  // 201 → message persisté : on le renvoie pour remplacer l'optimiste (id réel). On
  // reporte `clientMessageId` (absent du DTO serveur) pour la dédup de l'écho WS.
  const saved: PostVoteUserDTO = await res.json();
  return {
    id: saved.id,
    content: saved.content,
    createdAt: saved.createdAt,
    author: saved.author,
    postParentId: saved.postParentId,
    clientMsgId: clientMessageId,
  };
}

/** Modifier le contenu d'un message existant. */
export async function editMessage(
  forumID: number,
  messageId: number,
  content: string
): Promise<void> {
  const res = await apiFetch(`/api/forums/${forumID}/posts/${messageId}`, {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      content,
    }),
  });

  if (!res.ok) {
    throw new Error('Échec de la modification du message');
  }
}

/** Supprimer un message. */
export async function deleteMessage(forumID: number, messageId: number): Promise<void> {
  const res = await apiFetch(`/api/forums/${forumID}/posts/${messageId}`, {
    method: 'DELETE',
  });

  if (!res.ok) {
    throw new Error('Échec de la suppression du message');
  }
}

// ── Forum ('Thread') ───────────────────────────────────────────────────────────

/** Id numérique de l'utilisateur courant (lu du localStorage, comme le reste du fichier). */
function currentUserId(): number {
  return Number(localStorage.getItem('moodit_user_id')) || 0;
}

/**
 * PostVoteUserDTO (backend) → ForumPost (modèle). Le vote PROPRE de l'utilisateur
 * (`userVoteValue`) va dans `votes` — attribué à SON id, pour que le front surligne le
 * bon bouton. Le reste du score va dans `othersVoteTotal` (le backend n'envoie qu'un
 * agrégat, pas la liste complète des votes). Score affiché = othersVoteTotal + vote propre.
 */
function toForumPost(p: PostVoteUserDTO): ForumPost {
  const myVote = p.userVoteValue ?? 0;
  return {
    id: p.id,
    content: p.content,
    createdAt: p.createdAt,
    title: p.title,
    isPinned: p.isPinned,
    author: p.author,
    votes: myVote ? [{ userId: currentUserId(), value: myVote as 1 | -1 }] : [],
    othersVoteTotal: (p.voteTotalValue ?? 0) - myVote,
    replyCount: p.childrenCount,
    replies: undefined,
    color: p.color ?? undefined,
    expiresAt: p.expiresAt ?? undefined,
  };
}

/**
 * Charger une PAGE de sujets RACINES d'un forum (infinite scroll « charger plus »), SANS leurs
 * réponses (chargement paresseux via fetchReplies). `before` = id du plus ancien sujet déjà
 * affiché (absent = page la plus récente) ; `limit` = taille de page. Renvoyés du plus récent
 * au plus ancien.
 */
export async function fetchThreads(
  forumId: number,
  before?: number,
  limit = 20
): Promise<ForumPost[]> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (before != null) params.set('before', String(before));
  const res = await apiFetch(`/api/forums/${forumId}/posts?${params.toString()}`);
  if (!res.ok) throw new Error('Échec chargement des sujets');
  const data: PostVoteUserDTO[] = await res.json();
  return data.map(toForumPost);
}

/**
 * Charger les réponses DIRECTES (enfants immédiats) d'un post, au moment où l'utilisateur
 * déplie le fil.
 */
export async function fetchReplies(forumId: number, postId: number): Promise<ForumPost[]> {
  // Endpoint dédié : renvoie DIRECTEMENT la liste des réponses immédiates (enfants),
  // sans query param fragile. Robuste au passage gateway/proxy.
  const res = await apiFetch(`/api/forums/${forumId}/posts/${postId}/replies`);
  if (!res.ok) throw new Error('Échec chargement des réponses');
  const data: PostVoteUserDTO[] = await res.json();
  return data.map(toForumPost);
}

/**
 * Publier un sujet ou une réponse dans le forum `forumId` (réponse si `parentId`, avec un
 * `title` pour un sujet racine). Renvoie le post persisté (id réel) en conservant le
 * `clientPostId` pour la réconciliation optimiste ↔ écho WebSocket.
 */
export async function createPost(
  forumId: number,
  content: string,
  parentId: number | null,
  clientPostId: string,
  title?: string
): Promise<ForumPost> {
  // L'identité vient du JWT (cookie), résolue par le gateway → pas de X-User-Email côté client
  // (le gateway écrase toute valeur cliente). Cohérent avec sendMessage / votePost.
  const res = await apiFetch('/api/forums/posts', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      forumId,
      parentPostId: parentId,
      content,
      title: title ?? null,
      clientPostId,
    }),
  });

  if (!res.ok) {
    throw new Error('Échec de la publication du post');
  }

  // 201 → post persisté : on le renvoie pour remplacer l'optimiste (id réel), même
  // forme que fetchThreads. `clientPostId` reporté pour la dédup de l'écho WS.
  const saved: PostVoteUserDTO = await res.json();
  return { ...toForumPost(saved), clientPostId };
}

/** Modifier le contenu d'un post ; `title` (sujet racine 'Thread') envoyé s'il est fourni. */
export async function editPost(
  forumId: number,
  postId: number,
  content: string,
  title?: string
): Promise<void> {
  const res = await apiFetch(`/api/forums/${forumId}/posts/${postId}`, {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(title !== undefined ? { content, title } : { content }),
  });

  if (!res.ok) {
    throw new Error('Échec de la modification du post');
  }
}

/** Supprimer un post ainsi que tout son sous-fil (cascade côté base). */
// ── Annonces ('Announcement') ─────────────────────────────────────────────
// Une annonce est un post racine du canal d'annonces du cours : mêmes routes que le forum.

/** Champs saisis dans le formulaire d'annonce. `expiresAt` ISO UTC, null = jamais. */
export interface AnnouncementDraft {
  title: string;
  content: string;
  color: string;
  expiresAt: string | null;
}

/** Taille d'une page d'annonces : une page pleine laisse supposer qu'il en reste d'autres. */
export const ANNOUNCEMENTS_PAGE_SIZE = 20;

/**
 * Une PAGE d'annonces, de la plus récente à la plus ancienne, avant l'annonce `before` (id ;
 * absent = les plus récentes). Sans `includeExpired`, le backend écarte les expirées ; avec, il
 * les renvoie (réservé au personnel du cours).
 */
export async function fetchAnnouncements(
  forumId: number,
  includeExpired = false,
  before?: number
): Promise<ForumPost[]> {
  const params = new URLSearchParams({ limit: String(ANNOUNCEMENTS_PAGE_SIZE) });
  if (includeExpired) params.set('includeExpired', 'true');
  if (before != null) params.set('before', String(before));
  const res = await apiFetch(`/api/forums/${forumId}/posts?${params.toString()}`);
  if (!res.ok) throw new Error('Échec du chargement des annonces');
  const data: PostVoteUserDTO[] = await res.json();
  return data.map(toForumPost);
}

/** Publier une annonce ; renvoie l'annonce persistée (id réel). */
export async function createAnnouncement(
  forumId: number,
  draft: AnnouncementDraft
): Promise<ForumPost> {
  const res = await apiFetch('/api/forums/posts', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ forumId, parentPostId: null, ...draft }),
  });
  if (!res.ok) throw new Error("Échec de la publication de l'annonce");
  const saved: PostVoteUserDTO = await res.json();
  return toForumPost(saved);
}

/**
 * Modifier une annonce. Le backend ne change que les champs fournis : « jamais » (`expiresAt`
 * null) est donc envoyé explicitement par `clearExpiresAt`.
 */
export async function updateAnnouncement(
  forumId: number,
  postId: number,
  draft: AnnouncementDraft
): Promise<void> {
  const res = await apiFetch(`/api/forums/${forumId}/posts/${postId}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...draft, clearExpiresAt: draft.expiresAt === null }),
  });
  if (!res.ok) throw new Error("Échec de la modification de l'annonce");
}

export async function deletePost(forumId: number, postId: number): Promise<void> {
  const res = await apiFetch(`/api/forums/${forumId}/posts/${postId}`, {
    method: 'DELETE',
  });

  if (!res.ok) {
    throw new Error('Échec de la suppression du post');
  }
}

/**
 * Enregistrer le vote de l'utilisateur sur un post. `value` = DIRECTION cliquée
 * (+1 ou -1) — jamais 0. Le backend applique un modèle « toggle » (cf.
 * ForumService.addVoteToPost) : pas de vote → crée ; même valeur re-envoyée →
 * supprime (annulation) ; valeur opposée → bascule. La table Vote impose
 * CHECK(value_ IN (-1, 1)) : envoyer 0 déclencherait une erreur BD, d'où la
 * direction brute. `forumId` est requis (le DTO cible le post PAR son forum).
 * L'utilisateur vient du JWT (X-User-Email injecté par le gateway).
 */
export async function votePost(
  forumId: number,
  postId: number,
  value: 1 | -1
): Promise<void> {
  const res = await apiFetch('/api/forums/posts/votes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ forumId, postId, voteValue: value }),
  });
  if (!res.ok) throw new Error('Échec du vote');
}

// ── Horaire (#206) : données FICTIVES, en attendant une API ────────────────────────────────────────

/** Pas d'API d'horaire : la page n'existe qu'en développement ; en production, l'écran d'attente. */
export function scheduleAvailable(): boolean {
  return import.meta.env.DEV;
}

/** Séances de la semaine qui commence au dimanche `weekStart`, pour les cours donnés. */
export async function fetchSchedule(
  weekStart: Date,
  courses: ScheduleCourse[]
): Promise<ScheduleSession[]> {
  return demoSchedule(weekStart, courses);
}

/** Tâches et remises de la semaine qui commence au dimanche `weekStart`. */
export async function fetchScheduleTasks(weekStart: Date): Promise<ScheduleTask[]> {
  return demoTasks(weekStart);
}

export async function createScheduleTask(input: ScheduleTaskInput): Promise<ScheduleTask> {
  return addDemoTask(input);
}

export async function updateScheduleTask(id: number, input: ScheduleTaskInput): Promise<ScheduleTask> {
  return updateDemoTask(id, input);
}

export async function deleteScheduleTask(id: number): Promise<void> {
  deleteDemoTask(id);
}

/** Couleurs que l'utilisateur a choisies pour ses cours dans l'horaire. */
export async function fetchScheduleCourseColors(): Promise<Record<number, ScheduleColor>> {
  return demoCourseColors();
}

export async function setScheduleCourseColor(courseId: number, color: ScheduleColor): Promise<void> {
  setDemoCourseColor(courseId, color);
}

/** Séance ajoutée par l'enseignant : toutes ses occurrences, si elle se répète. */
export async function createScheduleSessions(input: ScheduleSessionInput): Promise<ScheduleSession[]> {
  return addDemoSessions(input);
}

/** Séance modifiée par l'enseignant : celle-ci, ou toute sa série. */
export async function updateScheduleSessions(
  session: ScheduleSession,
  input: ScheduleSessionInput,
  scope: ScheduleSessionScope
): Promise<void> {
  updateDemoSessions(session, input, scope);
}

export async function deleteScheduleSessions(
  session: ScheduleSession,
  scope: ScheduleSessionScope
): Promise<void> {
  deleteDemoSessions(session, scope);
}

// ── Devoirs (#252) : données FICTIVES, en mémoire, en attendant une API ───────────────────────────

/** Pas d'API de devoirs : l'interface n'existe qu'en développement, jamais en production. */
export function assignmentsAvailable(): boolean {
  return import.meta.env.DEV;
}

const demoAssignmentsByCourse = new Map<number, Assignment[]>();

function courseAssignments(courseId: number): Assignment[] {
  let assignments = demoAssignmentsByCourse.get(courseId);
  if (!assignments) {
    assignments = demoAssignments(courseId, new Date());
    demoAssignmentsByCourse.set(courseId, assignments);
    assignments.filter((a) => a.teamSize).forEach(syncTeam);
  }
  return assignments;
}

/** Devoirs d'un cours ; les brouillons pour le prof seulement. */
export async function fetchAssignments(
  courseId: number,
  includeDrafts = false
): Promise<Assignment[]> {
  return courseAssignments(courseId).filter((a) => includeDrafts || a.isPublished);
}

/** Simule la remise d'un fichier : remplace la remise précédente, s'il y en a une. */
export async function submitAssignment(
  courseId: number,
  assignmentId: number,
  fileNames: string[]
): Promise<Assignment> {
  const assignment = courseAssignments(courseId).find((a) => a.id === assignmentId);
  if (!assignment) throw new Error('Devoir introuvable');
  const now = new Date();
  assignment.submission = {
    fileNames,
    submittedAt: now.toISOString(),
    late: assignment.dueAt != null && now > new Date(assignment.dueAt),
    submittedBy: assignment.team ? 'Vous' : undefined,
  };
  return assignment;
}

/** Crée un devoir, publié ou en brouillon, dans le cours. */
export async function createAssignment(
  courseId: number,
  draft: AssignmentDraft
): Promise<Assignment> {
  const assignments = courseAssignments(courseId);
  const assignment: Assignment = {
    ...draft,
    id: Math.max(...assignments.map((a) => a.id)) + 1,
    courseId,
    submittedCount: 0,
    gradedCount: 0,
    // Un devoir en équipe compte ses équipes, formées ensuite : aucune au départ.
    studentCount: draft.teamSize ? 0 : 32,
  };
  assignments.unshift(assignment);
  if (draft.teamSize) demoTeamsByAssignment.set(assignment.id, []);
  return assignment;
}

/** Enregistre les changements d'un devoir. */
export async function updateAssignment(
  courseId: number,
  assignmentId: number,
  draft: AssignmentDraft
): Promise<Assignment> {
  const assignment = courseAssignments(courseId).find((a) => a.id === assignmentId);
  if (!assignment) throw new Error('Devoir introuvable');
  // Un champ vidé dans la fenêtre doit disparaître : `...draft` le met à undefined.
  const wasTeam = assignment.teamSize != null;
  Object.assign(assignment, draft);
  if (wasTeam !== (draft.teamSize != null)) {
    // Passage entre individuel et équipe : les lignes du suivi ne correspondent plus.
    demoRowsByAssignment.delete(assignmentId);
    assignment.studentCount = 32;
    assignment.team = undefined;
    if (draft.teamSize) demoTeamsByAssignment.set(assignmentId, []);
  }
  if (draft.teamSize) syncTeam(assignment);
  return assignment;
}

const demoRowsByAssignment = new Map<number, AssignmentStudentRow[]>();

function assignmentRows(assignment: Assignment): AssignmentStudentRow[] {
  let rows = demoRowsByAssignment.get(assignment.id);
  if (!rows) {
    rows = demoStudentRows(assignment, new Date());
  }
  if (assignment.teamSize) {
    // Une ligne par équipe : les équipes ont pu changer depuis la dernière lecture.
    const previous = rows;
    rows = assignmentTeams(assignment).map((team) => ({
      ...(previous.find((row) => row.id === team.id) ?? {
        id: team.id,
        status: 'missing' as const,
        files: [],
      }),
      studentName: team.name,
      members: team.members,
    }));
  }
  demoRowsByAssignment.set(assignment.id, rows);
  return rows;
}

/** Suivi des remises d'un devoir, une ligne par étudiant. */
export async function fetchAssignmentSubmissions(
  assignment: Assignment
): Promise<AssignmentStudentRow[]> {
  return assignmentRows(assignment).map((row) => ({ ...row }));
}

/** Remise à noter, avec son devoir et les remises voisines. L'id porte celui du devoir. */
export async function fetchSubmission(
  courseId: number,
  submissionId: number
): Promise<{ assignment: Assignment; rows: AssignmentStudentRow[] }> {
  const assignmentId = Math.floor(submissionId / 100);
  const assignment = courseAssignments(courseId).find((a) => a.id === assignmentId);
  if (!assignment) throw new Error('Remise introuvable');
  return { assignment, rows: await fetchAssignmentSubmissions(assignment) };
}

/** Enregistre la note et le commentaire d'une remise. */
export async function gradeSubmission(
  courseId: number,
  submissionId: number,
  grade: SubmissionGrade
): Promise<AssignmentStudentRow> {
  const { assignment } = await fetchSubmission(courseId, submissionId);
  const row = assignmentRows(assignment).find((r) => r.id === submissionId);
  if (!row || row.status === 'missing') throw new Error('Remise introuvable');
  if (row.status !== 'graded') assignment.gradedCount += 1;
  row.status = 'graded';
  row.grade = `${grade.score} / 20`;
  row.comment = grade.comment;
  return { ...row };
}

const demoTeamsByAssignment = new Map<number, AssignmentTeam[]>();

function assignmentTeams(assignment: Assignment): AssignmentTeam[] {
  let teams = demoTeamsByAssignment.get(assignment.id);
  if (!teams) {
    teams = demoTeams(assignment);
    demoTeamsByAssignment.set(assignment.id, teams);
  }
  return teams;
}

/** Remet à jour ce que le devoir dit de ses équipes : leur nombre, et celle de l'étudiant fictif. */
function syncTeam(assignment: Assignment): void {
  const teams = assignmentTeams(assignment);
  assignment.studentCount = teams.length;
  assignment.team = teams.find((team) => team.members.includes(DEMO_STUDENT));
}

function teamAssignment(courseId: number, assignmentId: number): Assignment {
  const assignment = courseAssignments(courseId).find((a) => a.id === assignmentId);
  if (!assignment?.teamSize) throw new Error('Devoir en équipe introuvable');
  return assignment;
}

/** Les équipes d'un devoir, et les étudiants sans équipe. */
export async function fetchAssignmentTeams(
  courseId: number,
  assignmentId: number
): Promise<AssignmentTeams> {
  const teams = assignmentTeams(teamAssignment(courseId, assignmentId));
  const placed = new Set(teams.flatMap((team) => team.members));
  return {
    teams: teams.map((team) => ({ ...team, members: [...team.members] })),
    unassigned: demoCourseStudents().filter((student) => !placed.has(student)),
  };
}

/** Enregistre les équipes du prof. Un id négatif marque une nouvelle équipe. */
export async function saveAssignmentTeams(
  courseId: number,
  assignmentId: number,
  teams: AssignmentTeam[]
): Promise<Assignment> {
  const assignment = teamAssignment(courseId, assignmentId);
  let nextId = Math.max(assignment.id * 100 - 1, ...teams.map((team) => team.id)) + 1;
  demoTeamsByAssignment.set(
    assignmentId,
    teams.map((team) => ({ ...team, id: team.id < 0 ? nextId++ : team.id }))
  );
  syncTeam(assignment);
  return assignment;
}

/** L'étudiant rejoint une équipe qui a encore de la place. */
export async function joinAssignmentTeam(
  courseId: number,
  assignmentId: number,
  teamId: number
): Promise<Assignment> {
  const assignment = teamAssignment(courseId, assignmentId);
  const team = assignmentTeams(assignment).find((t) => t.id === teamId);
  if (!team || team.members.length >= (assignment.teamSize ?? 0)) {
    throw new Error('Équipe complète');
  }
  team.members.push(DEMO_STUDENT);
  syncTeam(assignment);
  return assignment;
}

/** L'étudiant crée une équipe, dont il est le premier membre. */
export async function createAssignmentTeam(
  courseId: number,
  assignmentId: number
): Promise<Assignment> {
  const assignment = teamAssignment(courseId, assignmentId);
  const teams = assignmentTeams(assignment);
  let number = teams.length + 1;
  while (teams.some((team) => team.name === `Équipe ${number}`)) number += 1;
  const id = Math.max(assignment.id * 100 - 1, ...teams.map((team) => team.id)) + 1;
  teams.push({ id, name: `Équipe ${number}`, members: [DEMO_STUDENT] });
  syncTeam(assignment);
  return assignment;
}

/** L'étudiant quitte son équipe ; une équipe vide disparaît. */
export async function leaveAssignmentTeam(
  courseId: number,
  assignmentId: number
): Promise<Assignment> {
  const assignment = teamAssignment(courseId, assignmentId);
  const remaining = assignmentTeams(assignment)
    .map((team) => ({ ...team, members: team.members.filter((m) => m !== DEMO_STUDENT) }))
    .filter((team) => team.members.length > 0);
  demoTeamsByAssignment.set(assignmentId, remaining);
  syncTeam(assignment);
  return assignment;
}

// ── Horaire et devoirs (#258) : les dates de remise des devoirs deviennent les remises de l'horaire ──

/** Remises de la semaine : les devoirs publiés des cours donnés, à leur date de remise. */
export async function fetchScheduleDeadlines(
  weekStart: Date,
  courses: ScheduleCourse[]
): Promise<ScheduleTask[]> {
  if (!assignmentsAvailable()) return [];
  const weekEnd = new Date(weekStart);
  weekEnd.setDate(weekEnd.getDate() + 7);
  return courses.flatMap((course) =>
    courseAssignments(course.id)
      .filter((a) => a.isPublished && a.dueAt && new Date(a.dueAt) >= weekStart && new Date(a.dueAt) < weekEnd)
      .map((a) => ({
        // Id négatif : il ne croise jamais celui d'une tâche de l'agenda.
        id: -(course.id * 1000 + a.id),
        title: a.title,
        start: a.dueAt!,
        end: a.dueAt!,
        courseId: course.id,
        reminder: null,
        notes: a.instructions,
        color: 'rose' as const,
        // Remis : la remise est faite ; elle quitte « Mes tâches ».
        done: a.submission != null,
        allDay: false,
        deadline: true,
        courseDeadline: true,
        assignmentId: a.id,
      }))
  );
}
