import { EXECUTION_BUSY_MESSAGE } from '../MainPanel/QuizView/quizAttempt';

/**
 * Libellés du corps « Tester » (prévisualisation d'une question). Passés via
 * `labels` (en Partial) ; les champs omis prennent les défauts.
 */
export interface QuestionTestLabels {
  /** Bandeau d'information en tête. */
  infoBanner: string;
  /**
   * Avis d'une question dont un harnais n'a pas pu tourner (#116), pour l'ENSEIGNANT : l'avis
   * de l'étudiant (« vaut 0 ») n'est vrai que pour un quiz sans relecture.
   */
  notGradedNotice: string;
  /** Message d'erreur si l'évaluation du code échoue. */
  evalError: string;
  /** Message si le service d'exécution refuse faute de place (trop d'exécutions en cours). */
  evalBusy: string;
  /** Bouton « réessayer » (après correction). */
  retry: string;
  /** Bouton « corriger ». */
  correct: string;
}

/** Textes par défaut (FR) de la prévisualisation de question. */
export const defaultQuestionTestLabels: QuestionTestLabels = {
  infoBanner: 'Prévisualisation : réponds comme un étudiant, puis « Corriger ».',
  notGradedNotice:
    'Un harnais n’a pas pu tourner contre ce code : avec relecture, la tentative irait à l’enseignant ; sans relecture (formatif), la question vaudrait 0.',
  evalError: "L'évaluation du code a échoué. Réessayez.",
  evalBusy: EXECUTION_BUSY_MESSAGE,
  retry: 'Réessayer',
  correct: 'Corriger',
};
