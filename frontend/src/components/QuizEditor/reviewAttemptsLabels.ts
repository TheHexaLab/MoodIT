/**
 * Libellés du corps « Tentatives à revoir » d'un quiz (#116) : tentatives dont la correction
 * automatique a échoué et que core a gardées pour l'enseignant (harnais qui n'a pas pu tourner,
 * relance en échec, ou plafond d'échecs sans verdict atteint — cf. REVIEW_REASON,
 * QuizView/quizAttempt.ts), avec le diagnostic et la notation manuelle des questions bloquées.
 * Passés via `labels` (en Partial) ; les champs omis prennent les défauts.
 */
export interface ReviewAttemptsLabels {
  /** Explication en tête de liste. */
  intro: string;
  /** État de chargement. */
  loading: string;
  /** Liste vide. */
  empty: string;
  /** Ligne : « Tentative N ». */
  attemptLabel: (attemptNo: number) => string;
  /**
   * Sous-ligne : date de soumission et nombre d'échecs sans verdict. Le compte est celui de
   * l'étudiant sur ce quiz, remis à zéro par toute correction aboutie : à 0, il n'est pas affiché.
   */
  attemptSub: (submittedAt: string | null, failures: number) => string;
  /** Bouton de relance. */
  regrade: string;
  /** aria-label du bouton de relance. */
  regradeAria: (studentName: string, attemptNo: number) => string;
  /** Bouton « Réessayer » (échec du chargement). */
  retry: string;
  /** Titre du diagnostic d'un harnais qui n'a pas pu tourner. */
  reasonTitle: string;
  /** Bouton qui ouvre la notation manuelle. */
  manualGrade: string;
  /** aria-label du bouton de notation manuelle. */
  manualGradeAria: (studentName: string, attemptNo: number) => string;
  /** Explication en tête du panneau de notation manuelle. */
  manualIntro: string;
  /** Question Code sans réponse de l'étudiant. */
  noCode: string;
  /** Case d'un cas de test : nom et pondération. */
  testCaseLabel: (name: string, weight: number) => string;
  /** Enregistrer la note manuelle. */
  manualSave: string;
  /** Fermer le panneau sans noter. */
  manualCancel: string;
  /** Mettre 0 à tous les cas des questions bloquées, cases cochées ou non (#116). */
  manualZero: string;
  /** aria-label du bouton « Mettre 0 ». */
  manualZeroAria: string;
  /** « Question N » : position dans le quiz, celle que nomme le diagnostic. */
  questionFallback: (index: number) => string;
}

/** Date courte (fr-CA) d'une soumission, ou null. */
function formatDate(iso: string | null): string | null {
  if (!iso) return null;
  const date = new Date(iso);
  return Number.isNaN(date.getTime())
    ? null
    : date.toLocaleString('fr-CA', { dateStyle: 'medium', timeStyle: 'short' });
}

/** Textes par défaut (FR). */
export const defaultReviewAttemptsLabels: ReviewAttemptsLabels = {
  intro:
    "La correction automatique de ces tentatives n'a pas abouti : un harnais n'a pas pu être exécuté (le diagnostic est affiché), le code de l'étudiant faisait peut-être tomber le conteneur de correction, ou une relance a elle-même échoué. Relancez la correction (par exemple après avoir corrigé le harnais ou le code de départ) ou notez la tentative à la main.",
  loading: 'Chargement des tentatives…',
  empty: 'Aucune tentative à revoir.',
  attemptLabel: (attemptNo) => `Tentative ${attemptNo}`,
  attemptSub: (submittedAt, failures) => {
    const date = formatDate(submittedAt);
    const count = failures > 0 ? `${failures} échec${failures > 1 ? 's' : ''} sans verdict` : '';
    const when = date ? `Soumise le ${date}` : '';
    return [when, count].filter(Boolean).join(' · ');
  },
  regrade: 'Relancer la correction',
  regradeAria: (studentName, attemptNo) =>
    `Relancer la correction de la tentative ${attemptNo} de ${studentName}`,
  retry: 'Réessayer',
  reasonTitle: 'Diagnostic',
  manualGrade: 'Noter manuellement',
  manualGradeAria: (studentName, attemptNo) =>
    `Noter manuellement la tentative ${attemptNo} de ${studentName}`,
  manualIntro:
    "Cochez les cas de test que le code soumis réussit. Un cas non coché vaut 0. Seules les questions Code qui n'ont pas pu être corrigées sont listées : les autres questions, Code comprises, gardent leur correction automatique.",
  noCode: "Aucun code soumis pour cette question.",
  testCaseLabel: (name, weight) => `${name} (pondération ${weight})`,
  manualSave: 'Enregistrer la note',
  manualCancel: 'Annuler',
  manualZero: 'Mettre 0',
  manualZeroAria: 'Mettre 0 à toutes les questions de cette tentative qui restent à revoir',
  questionFallback: (index) => `Question ${index}`,
};
