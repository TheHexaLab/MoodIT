/**
 * Contrats de la PASSATION d'un quiz (côté étudiant), pensés API-ready : les
 * formes échangées avec le backend (chargement du détail, soumission, résultat
 * corrigé) sont isolées ici, indépendamment du rendu.
 *
 * Règle de correction (rappel du modèle) : la vérité de correction est SERVEUR.
 * Le front envoie les réponses brutes (`QuizSubmission`) et reçoit un
 * `QuizResult` déjà corrigé. En l'absence de backend (mode mock), un grader de
 * prévisualisation local le calcule à partir des données embarquées (voir
 * `grading.ts`) — sauf le code, qui ne s'exécute pas dans le navigateur.
 */

import {
  type DragItem,
  type Quiz,
  type Question,
  type QuestionType,
  type TestCase,
} from '../../../types/domain';

/** Valeur synchrone ou asynchrone : un callback d'API peut retourner une Promise. */
export type MaybePromise<T> = T | Promise<T>;

/**
 * Réponse de l'étudiant à UNE question, forme normalisée par famille de type.
 * `kind` regroupe les types qui partagent la même saisie :
 * - `choice`   → Vrai/Faux, Choix unique (≤ 1 id), Choix multiple (n ids).
 * - `ordering` → ids des `Drag_Item` dans l'ordre choisi.
 * - `matching` → placement `dragItemId → groupName` (null = non classé).
 * - `coding`   → code source saisi.
 */
export type QuestionAnswer =
  | { kind: 'choice'; answerIds: number[] }
  | { kind: 'ordering'; itemIds: number[] }
  | { kind: 'matching'; placement: Record<number, string | null> }
  | { kind: 'coding'; code: string };

/** État des réponses d'une tentative, indexé par `Question.id`. */
export type AttemptAnswers = Record<number, QuestionAnswer>;

/** Famille de saisie d'un type de question (mappe `QuestionType` → `QuestionAnswer.kind`). */
export function answerKindFor(qType: QuestionType): QuestionAnswer['kind'] {
  switch (qType) {
    case 'true_false':
    case 'single_choice':
    case 'multiple_choice':
      return 'choice';
    case 'ordering':
      return 'ordering';
    case 'matching':
      return 'matching';
    case 'coding':
      return 'coding';
  }
}

/**
 * Ordre de départ d'une Remise en ordre, jamais l'ordre correct : la question ne s'ouvre pas
 * déjà résolue. En PASSATION, `correctOrder` est absent et le serveur envoie déjà un ordre de
 * départ fixe (le même à chaque chargement), garanti différent de l'ordre attendu (#28, #211) :
 * il est gardé tel quel (le remélanger ici pourrait retomber sur la solution). Avec
 * `correctOrder` (aperçu de l'éditeur), mélange local garanti différent. (≤ 1 élément → tel quel.)
 */
function shuffledOrderingItemIds(items: DragItem[]): number[] {
  if (items.every((d) => d.correctOrder == null)) return items.map((d) => d.id);
  const correct = [...items]
    .sort((a, b) => (a.correctOrder ?? 0) - (b.correctOrder ?? 0))
    .map((d) => d.id);
  if (correct.length < 2) return correct;

  const shuffled = [...correct];
  const isCorrectOrder = () => shuffled.every((id, i) => id === correct[i]);
  do {
    for (let i = shuffled.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
    }
  } while (isCorrectOrder());
  return shuffled;
}

/** Réponse vide (état initial) pour une question donnée. */
export function emptyAnswer(question: Question): QuestionAnswer {
  switch (answerKindFor(question.qType)) {
    case 'choice':
      return { kind: 'choice', answerIds: [] };
    case 'ordering':
      // Ordre de départ MÉLANGÉ (jamais l'ordre correct), pour que l'étudiant ait
      // toujours quelque chose à réordonner.
      return { kind: 'ordering', itemIds: shuffledOrderingItemIds(question.dragItems ?? []) };
    case 'matching':
      // Tous les éléments commencent « non classés » (dans la réserve).
      return {
        kind: 'matching',
        placement: Object.fromEntries((question.dragItems ?? []).map((d) => [d.id, null])),
      };
    case 'coding':
      return { kind: 'coding', code: question.startCode ?? '' };
  }
}

/** Construit l'état de réponses initial d'un quiz (une entrée par question). */
export function initAnswers(quiz: Quiz): AttemptAnswers {
  const answers: AttemptAnswers = {};
  for (const q of quiz.questions ?? []) answers[q.id] = emptyAnswer(q);
  return answers;
}

/**
 * Fusionne les réponses courantes avec un quiz RECHARGÉ : conserve ce que l'étudiant a
 * déjà saisi tant que ça reste valide (même type, options/éléments encore présents), et
 * repart à vide pour les questions nouvelles ou dont la structure a changé.
 */
export function mergeAnswers(quiz: Quiz, previous: AttemptAnswers): AttemptAnswers {
  const answers: AttemptAnswers = {};
  for (const q of quiz.questions ?? []) answers[q.id] = mergeAnswer(q, previous[q.id]);
  return answers;
}

function mergeAnswer(question: Question, prev: QuestionAnswer | undefined): QuestionAnswer {
  const fresh = emptyAnswer(question);
  // Type de réponse changé (ou pas de réponse antérieure) → on repart de l'état vide.
  if (!prev || prev.kind !== fresh.kind) return fresh;
  switch (prev.kind) {
    case 'choice': {
      const valid = new Set((question.answers ?? []).map((a) => a.id));
      return { kind: 'choice', answerIds: prev.answerIds.filter((id) => valid.has(id)) };
    }
    case 'ordering': {
      // Garde l'ordre choisi pour les éléments encore présents ; ajoute les nouveaux à la fin.
      const ids = (question.dragItems ?? []).map((d) => d.id);
      const present = new Set(ids);
      const kept = prev.itemIds.filter((id) => present.has(id));
      const added = ids.filter((id) => !kept.includes(id));
      return { kind: 'ordering', itemIds: [...kept, ...added] };
    }
    case 'matching': {
      const placement: Record<number, string | null> = {};
      for (const d of question.dragItems ?? []) placement[d.id] = prev.placement[d.id] ?? null;
      return { kind: 'matching', placement };
    }
    case 'coding':
      return { kind: 'coding', code: prev.code };
  }
}

/** Une question a-t-elle reçu une réponse (pour l'indicateur « répondue ») ? */
export function isAnswered(answer: QuestionAnswer | undefined): boolean {
  if (!answer) return false;
  switch (answer.kind) {
    case 'choice':
      return answer.answerIds.length > 0;
    case 'ordering':
      return answer.itemIds.length > 0;
    case 'matching':
      return Object.values(answer.placement).some((g) => g != null);
    case 'coding':
      return answer.code.trim().length > 0;
  }
}

// ───────────────────────── Soumission & résultat (API) ─────────────────────────

/** Réponse d'une question telle qu'envoyée au backend. */
export interface SubmittedAnswer {
  questionId: number;
  /** Choix : ids des options cochées. */
  answerIds?: number[];
  /** Remise en ordre : ids des éléments dans l'ordre soumis. */
  orderedItemIds?: number[];
  /** Association : placement `dragItemId → groupName`. */
  placement?: Record<number, string | null>;
  /** Code : source soumise. */
  code?: string;
}

/** Charge utile de soumission d'une tentative. */
export interface QuizSubmission {
  quizId: number;
  answers: SubmittedAnswer[];
}

/** Détail de correction d'un item d'Association (pour l'écran de révision). */
export interface MatchingItemResult {
  itemId: number;
  chosenGroup: string | null;
  correctGroup: string;
  correct: boolean;
}

/** Détail de correction d'un harnais de question Code. */
export interface CodingTestResult {
  name: string;
  passed: boolean;
  /** Poids du harnais (Test_Case.weight) — pour afficher sa contribution au score. */
  weight: number;
  /**
   * Diagnostic d'execution-service (harnais au format framework refusé, harnais qui ne compile
   * pas, nom réservé…). Présent seulement dans « Tester » (enseignant, /exec/evaluate) : core
   * ne le transmet jamais à l'étudiant (CodingTestResultDTO n'a pas ce champ).
   */
  detail?: string | null;
  /**
   * Raison d'un échec, montrée à l'étudiant (#116) : code fixe, jamais le diagnostic brut (qui
   * peut citer le harnais, caché). Absente pour un cas réussi, ou un verdict antérieur à V10.
   */
  reason?: TestFailureReason | null;
  /** Erreur de compilation du code soumis SEUL, ou motif d'un refus de ce code. */
  reasonDetail?: string | null;
}

/**
 * Raisons d'un cas en échec (#116), miroir de `CodeVerdict` (core) et `FailureReason`
 * (execution-service). Une valeur inconnue (serveur plus récent) n'affiche rien.
 */
export type TestFailureReason =
  | 'failed'
  | 'compile_error'
  | 'crash'
  | 'time_limit'
  | 'budget'
  | 'not_graded'
  | 'tampering'
  | 'environment'
  | 'refused'
  | 'teacher'
  | 'no_code';

/**
 * Charge utile d'évaluation d'une question Code : le code soumis + les harnais à
 * exécuter (côté serveur). Le langage permet de choisir l'exécuteur. Utilisé pour
 * corriger une question Code à l'unité (ex. bouton « Tester » de l'éditeur).
 */
export interface CodeEvaluationInput {
  /** Nom du langage de la question (ex. « Python ») — le service d'exécution en a besoin. */
  language?: string;
  languageId?: number;
  code: string;
  testCases: TestCase[];
  /** Temps limite d'exécution d'un harnais (ms) choisi par le prof ; absent → défaut sandbox. */
  execTimeoutMs?: number;
  /**
   * Code de départ de la question (#22) : une fonction qu'il déclare est celle que l'énoncé
   * impose, et peut porter le nom d'une intégrée (`sum`, `max`) sans être refusée comme « Nom
   * réservé ». Il ne sert qu'en Python, JavaScript, TypeScript et Bash (CodeAssembler.notImposed,
   * execution-service). Java, C, C++ et Go refusent un nom réservé quel que soit ce code
   * (supervisor.py du runner) ; PHP, Rust et C# n'ont pas ce refus.
   */
  startCode?: string;
}

/**
 * Charge utile d'une EXÉCUTION SIMPLE (bouton « play ») : le code à lancer tel quel, sans harnais.
 * Le langage choisit l'exécuteur du sandbox.
 */
export interface RunCodeInput {
  language?: string;
  code: string;
}

/**
 * Sortie brute d'une exécution simple (miroir du `RunResult` backend). `stderr` porte la stack
 * trace en cas d'exception ; `signal` non nul (ex. SIGKILL) = interrompu (dépassement temps/mémoire).
 */
export interface RunResult {
  stdout: string;
  stderr: string;
  exitCode: number | null;
  signal: string | null;
  /** Sortie de compilation (langages compilés) — null pour Python. */
  compileOutput: string | null;
  timedOut: boolean;
}

/** Lance un code dans le sandbox et renvoie sa sortie (bouton « play » des éditeurs). */
export type RunCodeHandler = (input: RunCodeInput) => MaybePromise<RunResult>;

/**
 * Résultat corrigé d'UNE question (vérité serveur). `earned`/`max` pilotent
 * l'affichage du score ; les champs optionnels alimentent l'écran de révision
 * selon le type (réponses correctes, ordre attendu, placements, harnais).
 */
export interface QuestionResult {
  questionId: number;
  earned: number;
  max: number;
  /** Choix : ids corrects / ids choisis par l'étudiant. */
  correctAnswerIds?: number[];
  selectedAnswerIds?: number[];
  /** Remise en ordre : ordre attendu / ordre soumis (ids d'éléments). */
  correctOrder?: number[];
  submittedOrder?: number[];
  /** Association : détail par élément. */
  matching?: MatchingItemResult[];
  /**
   * Code : source RÉELLEMENT soumise par l'étudiant (vérité serveur), pour l'afficher en
   * révision. Sans ça, la relecture d'une tentative passée retombe sur le squelette de départ
   * (`Question.startCode`), l'état `answer` ayant été réinitialisé au template au chargement.
   */
  submittedCode?: string;
  /**
   * Code : résultat par harnais. `null` faute de verdict : question sans harnais, ou aucun verdict
   * enregistré pour les harnais actuels (harnais modifiés, question ajoutée après la tentative).
   */
  tests?: CodingTestResult[] | null;
}

/** Résultat corrigé d'une tentative complète. */
export interface QuizResult {
  quizId: number;
  /** Tentative correspondante (présent une fois soumise/chargée). */
  attemptId?: number;
  attemptNo?: number;
  earned: number;
  max: number;
  questions: QuestionResult[];
}

/**
 * Réponse d'une soumission ASYNCHRONE (HTTP 202) : la tentative est enregistrée et sa correction
 * (code) tourne en tâche de fond. Le résultat arrive ensuite par WebSocket (cf. {@link AttemptOutcome}).
 */
export interface AttemptAccepted {
  attemptId: number;
}

/**
 * Verdict PUSH d'une correction asynchrone (WebSocket `quiz:attempt-graded` / `-failed`), reçu par
 * l'auteur de la tentative. `ok=false` → la tentative a échoué à l'évaluation (code inévaluable) et
 * a été supprimée : l'étudiant peut renvoyer — SAUF avec `reason` {@link REVIEW_REASON} : la
 * tentative est GARDÉE et attend l'enseignant (cf. {@link REVIEW_REASON}).
 */
export interface AttemptOutcome {
  quizId: number;
  attemptId: number;
  ok: boolean;
  reason?: string;
  /**
   * Instant de RÉCEPTION (ms, horloge du navigateur), posé par le Dashboard, qui garde le dernier
   * verdict de chaque quiz pour la session. Sert à écarter, pour une soumission dont l'id est
   * inconnu, un verdict reçu AVANT son envoi : il ne peut pas être le sien (cf. outcomeMatches).
   */
  receivedAt?: number;
}

/**
 * Raison d'un `quiz:attempt-failed` dont la tentative est gardée « à revoir » (#116). Règle de
 * core (QuizService.failGrading) : une correction en échec garde la tentative si c'était une
 * RELANCE de l'enseignant (quelle que soit la cause, même avec un compte d'échecs à 0), ou si le
 * plafond d'échecs SANS VERDICT de l'étudiant sur ce quiz est atteint et que l'échec est lui-même
 * sans verdict ou que le quiz n'autorise pas de reprise. Sinon la tentative est supprimée.
 */
export const REVIEW_REASON = 'review';

/** Résumé d'une tentative (historique). */
export interface AttemptSummary {
  id: number;
  attemptNo: number;
  /** Points obtenus ; `null` pour une tentative « à revoir » (aucun verdict). */
  earned: number | null;
  max: number;
  submittedAt?: string;
  /**
   * `'done'` (corrigée) ou `'review'` : la correction automatique n'a pas abouti, la tentative
   * attend l'enseignant (#116). Absent = corrigée.
   */
  status?: 'done' | 'review';
  /**
   * Tentative à revoir : ids des questions Code qui attendent l'enseignant (#116), les autres
   * gardant leur correction automatique. Absent pour une tentative corrigée.
   */
  reviewQuestionIds?: number[] | null;
}

/** La tentative attend-elle l'enseignant (correction automatique impossible) ? */
export function isAwaitingReview(attempt: AttemptSummary | undefined | null): boolean {
  return attempt?.status === REVIEW_REASON;
}

/** Transforme l'état de réponses en charge utile de soumission. */
export function toSubmission(quiz: Quiz, answers: AttemptAnswers): QuizSubmission {
  const submitted: SubmittedAnswer[] = (quiz.questions ?? []).map((q) => {
    const a = answers[q.id];
    switch (a?.kind) {
      case 'choice':
        return { questionId: q.id, answerIds: a.answerIds };
      case 'ordering':
        return { questionId: q.id, orderedItemIds: a.itemIds };
      case 'matching':
        return { questionId: q.id, placement: a.placement };
      case 'coding':
        return { questionId: q.id, code: a.code };
      default:
        return { questionId: q.id };
    }
  });
  return { quizId: quiz.id, answers: submitted };
}

/**
 * Reconstruit l'état de réponses à partir d'une charge utile de soumission
 * (opération inverse de `toSubmission`). Sert au grader de prévisualisation
 * MOCK côté « serveur » (cf. `dashboardApi.submitQuiz`), qui reçoit une
 * `QuizSubmission` et veut la corriger via `gradeQuiz` (qui attend des `AttemptAnswers`).
 */
export function fromSubmission(quiz: Quiz, submission: QuizSubmission): AttemptAnswers {
  const byId = new Map(submission.answers.map((a) => [a.questionId, a]));
  const answers: AttemptAnswers = {};
  for (const q of quiz.questions ?? []) {
    const s = byId.get(q.id);
    switch (answerKindFor(q.qType)) {
      case 'choice':
        answers[q.id] = { kind: 'choice', answerIds: s?.answerIds ?? [] };
        break;
      case 'ordering':
        answers[q.id] = { kind: 'ordering', itemIds: s?.orderedItemIds ?? [] };
        break;
      case 'matching':
        answers[q.id] = { kind: 'matching', placement: s?.placement ?? {} };
        break;
      case 'coding':
        answers[q.id] = { kind: 'coding', code: s?.code ?? '' };
        break;
    }
  }
  return answers;
}

// ───────────────────────────── Handlers API-ready ─────────────────────────────

/**
 * Chargement du détail d'un quiz (questions embarquées). API-ready : fourni par
 * le parent (GET). Absent → la vue se rabat sur le quiz mock fourni en repli.
 */
export type FetchQuizHandler = (quizId: number) => MaybePromise<Quiz>;

/**
 * Soumission d'une tentative. API-ready : le backend enregistre la tentative de façon
 * ASYNCHRONE et répond `AttemptAccepted` (202 + id) ; le résultat corrigé arrive ensuite par
 * WebSocket ({@link AttemptOutcome}). Absent → le grader de prévisualisation local s'en charge
 * (résultat immédiat, sans passer par cette voie async).
 */
export type SubmitQuizHandler = (submission: QuizSubmission) => MaybePromise<AttemptAccepted>;

/**
 * Historique des tentatives de l'utilisateur sur un quiz (réhydratation). Liste vide →
 * pas encore tenté → on ouvre en passation. Absent → idem.
 */
export type FetchAttemptsHandler = (quizId: number) => MaybePromise<AttemptSummary[]>;

/** Chargement du détail corrigé d'UNE tentative (révision d'une tentative passée). */
export type FetchAttemptResultHandler = (
  quizId: number,
  attemptId: number
) => MaybePromise<QuizResult>;

/**
 * Statut d'une tentative de l'étudiant : en correction (`pending`), corrigée (`done`), à revoir
 * (`review`), ou `gone` (absente : correction en échec, tentative supprimée — HTTP 404).
 */
export type AttemptStatus = 'pending' | 'done' | 'review' | 'gone';

/**
 * Statut d'UNE tentative (GET …/attempts/{id}/status) : l'historique exclut les tentatives en
 * correction et ne dit donc rien d'une tentative supprimée dont le verdict a été manqué.
 */
export type FetchAttemptStatusHandler = (
  quizId: number,
  attemptId: number
) => MaybePromise<AttemptStatus>;

/** Message affiché quand le service d'exécution refuse faute de place (HTTP 429, #24). */
export const EXECUTION_BUSY_MESSAGE =
  "Trop d'exécutions en cours. Attends quelques secondes, puis réessaie.";

/**
 * Exécution refusée par le service d'exécution faute de place (HTTP 429) : sandbox saturé ou
 * trop d'exécutions en cours pour cet utilisateur. Rien n'a été exécuté ; réessayer plus tard
 * suffit. Distincte d'un échec générique pour afficher un message adapté.
 */
export class ExecutionBusyError extends Error {
  constructor() {
    super(EXECUTION_BUSY_MESSAGE);
    this.name = 'ExecutionBusyError';
  }
}

/**
 * Soumission REFUSÉE par le serveur : renvoyer la même réponse tout de suite serait refusé de
 * nouveau, d'où aucun « Réessayer ». Rien n'est enregistré par CET envoi.
 * - 400 : réponse mal formée, ou code au-delà de la taille acceptée (#116) ; le message du
 *   serveur dit quoi corriger (« Question 2 : le code soumis dépasse … ») ;
 * - 413 (gateway, raison `tooLarge`) : corps trop volumineux ;
 * - 409 « relance » (raison `regrading`) : refus temporaire, à renvoyer plus tard ;
 * - 409 « déjà soumis » (raison `alreadySubmitted`) : la tentative unique est déjà consommée
 *   (autre onglet…) ; la vue rouvre son résumé.
 */
export class SubmissionRejectedError extends Error {
  /**
   * `tooLarge` : corps refusé par le gateway (HTTP 413, au-delà de 1 Mo).
   * `regrading` : 409 de cause « relance » — quiz AVEC reprise dont l'enseignant relance la
   * correction de la tentative précédente ; refus TEMPORAIRE, à renvoyer plus tard (aucune attente : l'id relancé est déjà
   * connu, son verdict ne conclurait pas cet envoi).
   * `alreadySubmitted` : 409 « déjà soumis » (corps texte) — tentative unique déjà consommée
   * (autre onglet…) ; refus DÉFINITIF, la vue rouvre le résumé depuis l'historique.
   * Le texte affiché vient alors des libellés de la vue (`submitTooLarge`, `submitRegrading`,
   * `submitAlreadySubmitted`), pas de ce message.
   */
  readonly reason?: 'tooLarge' | 'regrading' | 'alreadySubmitted';

  constructor(message: string, reason?: 'tooLarge' | 'regrading' | 'alreadySubmitted') {
    super(message);
    this.name = 'SubmissionRejectedError';
    this.reason = reason;
  }
}

/**
 * Soumission refusée en 409 de cause « en_cours » : une tentative de l'étudiant est déjà en
 * correction sur ce quiz (index `uq_attempt_pending` de core ; ex. renvoi après le plafond
 * d'attente, autre onglet). La vue rejoint l'attente de cette correction, qui ouvre le résumé dès
 * que la tentative apparaît dans l'historique ou que son verdict est poussé. Les autres 409
 * (tentative unique déjà consommée, relance par l'enseignant) ne passent pas par ici.
 */
export class SubmissionInProgressError extends Error {
  /** Id de la tentative en correction, quand core le donne (sinon reconnue autrement). */
  readonly attemptId?: number;

  constructor(attemptId?: number) {
    super('Une tentative est déjà en cours de correction');
    this.name = 'SubmissionInProgressError';
    this.attemptId = attemptId;
  }
}
