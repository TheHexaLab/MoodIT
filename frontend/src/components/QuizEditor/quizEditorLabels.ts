import type { QuizListLabels } from './quizListLabels';
import type { QuizFormLabels } from './quizFormLabels';
import type { QuestionFormLabels } from './questionFormLabels';
import type { HarnessLabels } from './harnessLabels';
import type { QuestionTestLabels } from './questionTestLabels';
import type { ReviewAttemptsLabels } from './reviewAttemptsLabels';

/**
 * Libellés de l'ORCHESTRATEUR de l'éditeur de quiz (coquille `EditorShell` : titres /
 * sous-titres des vues, messages d'erreur, confirmations de suppression).
 */
export interface QuizEditorLabels {
  // ── Titres / sous-titres des vues (coquille) ──
  listTitle: string;
  listSubtitle: string;
  newQuizTitle: string;
  editQuizTitle: string;
  newQuestionTitle: string;
  editQuestionTitle: string;
  harnessTitle: string;
  testTitle: string;
  /** Titre de la vue « Tentatives à revoir » d'un quiz (#116). */
  reviewTitle: string;
  /** Sous-titre « Question N » d'une vue question/harnais/tester. */
  questionSubtitle: (index: number) => string;

  // ── Messages d'erreur (toasts dans le formulaire) ──
  loadError: string;
  saveError: string;
  /** Enregistrement refusé : quiz trop volumineux (413 du gateway). */
  saveTooLarge: string;
  /** Publication refusée : les harnais n'ont pas pu être vérifiés (503 de core, #116). */
  saveCheckUnavailable: string;
  /** 503 « en cours » : la vérification des harnais continue côté serveur (#116). */
  saveCheckRunning: string;
  /** 503 « busy » : un autre enregistrement du même compte attend déjà une vérification. */
  saveCheckBusy: string;
  deleteError: string;
  reorderError: string;
  /** Chargement des tentatives à revoir impossible (#116). */
  reviewLoadError: string;
  /** Relance d'une correction refusée ou impossible (#116). */
  regradeError: string;
  /** Notation manuelle refusée ou impossible (#116). */
  manualGradeError: string;

  // ── Confirmations de suppression ──
  deleteQuizTitle: string;
  deleteQuizBody: string;
  deleteQuestionTitle: string;
  deleteQuestionBody: string;

  // ── Confirmation de perte de modifications non enregistrées ──
  discardTitle: string;
  discardBody: string;
  /** Bouton « rester » (annule la fermeture). */
  discardCancel: string;
  /** Bouton « quitter sans enregistrer » (confirme la perte). */
  discardConfirm: string;
}

/** Textes par défaut (FR) de l'orchestrateur. */
export const defaultQuizEditorLabels: QuizEditorLabels = {
  listTitle: 'Modifier les quiz',
  listSubtitle: 'Glisse pour réorganiser · crée ou modifie les quiz',
  newQuizTitle: 'Nouveau quiz',
  editQuizTitle: 'Modifier le quiz',
  newQuestionTitle: 'Nouvelle question',
  editQuestionTitle: 'Modifier la question',
  harnessTitle: 'Harnais de test',
  testTitle: 'Tester la question',
  reviewTitle: 'Tentatives à revoir',
  questionSubtitle: (index) => `Question ${index}`.trim(),

  loadError: 'Chargement du quiz impossible.',
  saveError: "L'enregistrement a échoué. Réessayez.",
  saveTooLarge:
    "Ce quiz est trop volumineux pour être enregistré : réduisez ses harnais ou ses codes de départ.",
  saveCheckUnavailable:
    "Les harnais n'ont pas pu être vérifiés pour l'instant : réessayez dans un moment, ou enregistrez le quiz sans le publier.",
  saveCheckRunning:
    "La vérification des harnais prend plus de temps que prévu ; elle continue. Réessayez d'enregistrer dans quelques minutes : ce qui est déjà vérifié est conservé.",
  saveCheckBusy:
    "Un autre enregistrement de votre compte attend déjà la vérification de ses harnais : réessayez quand il sera terminé.",
  deleteError: 'La suppression a échoué.',
  reorderError: "Le réordonnancement a échoué. Vous n'avez peut-être pas les droits.",
  reviewLoadError: 'Chargement des tentatives à revoir impossible.',
  regradeError:
    "La relance a échoué : la tentative n'est peut-être plus à revoir, ou une correction est déjà en cours.",
  manualGradeError:
    "La note n'a pas été enregistrée : la tentative n'est peut-être plus à revoir.",

  deleteQuizTitle: 'Supprimer le quiz ?',
  deleteQuizBody:
    'Le quiz et toutes ses questions, réponses et soumissions seront définitivement supprimés. Cette action est irréversible.',
  deleteQuestionTitle: 'Supprimer la question ?',
  deleteQuestionBody:
    'La question et ses réponses seront définitivement supprimées. Cette action est irréversible.',

  discardTitle: 'Modifications non enregistrées',
  discardBody:
    'Des modifications non enregistrées seront perdues. Voulez-vous vraiment quitter sans enregistrer ?',
  discardCancel: "Continuer l'édition",
  discardConfirm: 'Quitter sans enregistrer',
};

/**
 * Ensemble de libellés exposé par `QuizEditor` : la coquille (`shell`) + une surcharge
 * partielle par sous-popup. Chaque section est optionnelle (défauts sinon).
 */
export interface QuizEditorLabelsBundle {
  shell?: Partial<QuizEditorLabels>;
  list?: Partial<QuizListLabels>;
  form?: Partial<QuizFormLabels>;
  question?: Partial<QuestionFormLabels>;
  harness?: Partial<HarnessLabels>;
  test?: Partial<QuestionTestLabels>;
  review?: Partial<ReviewAttemptsLabels>;
}
