import type { TestFailureReason } from '../quizAttempt';

/**
 * Libellés partagés des rendus de question (passation + révision). Passés via
 * `labels` (en Partial) sur `QuestionRenderer` ; les champs omis prennent les défauts.
 */
export interface QuestionLabels {
  /** Aide « choix multiple ». */
  multipleHelper: string;
  /** Aide « remise en ordre ». */
  orderingHelper: string;
  /** Aide « association ». */
  matchingHelper: string;
  /** Catégorie affichée pour un élément non classé (révision association). */
  unplacedGroup: string;
  /** Libellé « Ta réponse » (révision code). */
  yourAnswer: string;
  /** Libellé « Résultat des tests » (révision code). */
  testsResult: string;
  /** Note quand le détail des harnais n'est pas disponible. */
  serverNote: string;
  /**
   * Question Code sans verdict de test (question sans harnais, harnais remplacés depuis la
   * correction, question ajoutée après la tentative) : cause permanente, pas une correction en
   * cours — le résultat n'est lu qu'une fois la tentative corrigée.
   */
  notEvaluated: string;
  /**
   * Raison d'un cas en échec (#116), une phrase fixe par code : jamais le diagnostic du serveur,
   * qui peut citer le harnais (caché à l'étudiant).
   */
  failureReasons: Record<TestFailureReason, string>;
  /**
   * Question Code qui n'a pas pu être corrigée automatiquement sur un quiz sans relecture
   * (formatif) : elle vaut 0 (#116).
   */
  notGradedNotice: string;
  /** aria-label de l'erreur de compilation commune à tous les cas, montrée une fois. */
  sharedReasonDetailAria: string;
  /** aria-label de l'erreur de compilation du code soumis (bloc défilant). */
  reasonDetailAria: (testName: string) => string;
  /** aria-label du diagnostic de plusieurs lignes d'un harnais en échec (bloc défilant). */
  testDetailAria: (testName: string) => string;
  /** aria-label de l'éditeur de code (nom du langage). */
  codeAria: (language: string) => string;
  /** Libellé du bouton d'exécution (« play ») de l'éditeur de code. */
  runCode: string;
}

/** Textes par défaut (FR) des rendus de question. */
export const defaultQuestionLabels: QuestionLabels = {
  multipleHelper: 'Plusieurs réponses possibles.',
  orderingHelper: 'Glisse les éléments pour les réordonner.',
  matchingHelper: 'Glisse chaque étiquette dans la catégorie qui convient.',
  unplacedGroup: '—',
  yourAnswer: 'Ta réponse',
  testsResult: 'Résultat des tests',
  serverNote:
    "Les harnais de test sont exécutés côté serveur ; le détail n'est pas disponible ici.",
  notEvaluated: 'Non évalué : aucun verdict de test n’est disponible pour cette question.',
  failureReasons: {
    failed: 'Résultat incorrect, ou erreur pendant l’exécution.',
    compile_error: 'Ton code ne compile pas.',
    crash: 'Ton programme s’est arrêté brutalement (plantage ou mémoire épuisée).',
    time_limit: 'Temps limite dépassé : ton code est trop lent ou ne se termine pas.',
    budget: 'Non évalué : le temps total de correction était épuisé.',
    not_graded: 'Non corrigé automatiquement.',
    tampering: 'Incohérence détectée pendant la correction.',
    environment: 'Ton code a saturé ou modifié son espace de travail.',
    refused: 'Code refusé à la correction.',
    teacher: 'Non réussi selon ton enseignant.',
    no_code: 'Aucun code soumis.',
  },
  notGradedNotice:
    'Cette question n’a pas pu être corrigée automatiquement : elle vaut 0 pour ce quiz.',
  sharedReasonDetailAria: 'Erreur de compilation de ton code',
  reasonDetailAria: (testName) => `Erreur de compilation de ton code (« ${testName} »)`,
  testDetailAria: (testName) => `Diagnostic du harnais « ${testName} »`,
  codeAria: (language) => `Éditeur de code (${language})`,
  runCode: 'Exécuter',
};
