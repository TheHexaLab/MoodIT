package com.moodit.execution_service.dto;

/**
 * Raisons d'un cas en échec MONTRÉES À L'ÉTUDIANT (#116). Reprend les {@code REASON_*} du
 * superviseur ({@code docker/runners/common/supervisor.py}), sauf {@code platform} (job
 * incomplet, ramené à {@code failed} sur le « Tester », jamais montré), et ajoute
 * {@code refused} (refus motivé d'execution-service) ; côté front : {@code TestFailureReason}
 * ({@code QuizView/quizAttempt.ts}) et les libellés de {@code questions/questionLabels.ts}.
 * Des codes fixes : le détail brut d'un échec peut citer le harnais, et les tests sont cachés.
 */
public final class FailureReason {

    private FailureReason() {}

    /** Résultat faux, ou erreur pendant l'exécution (exception). */
    public static final String FAILED = "failed";
    /** Le code soumis ne compile pas (détail : sortie du compilateur sur lui SEUL, compilés). */
    public static final String COMPILE_ERROR = "compile_error";
    /** Arrêté par un signal : plantage, mémoire épuisée. */
    public static final String CRASH = "crash";
    /** Temps limite dépassé (exécution ou compilation). */
    public static final String TIME_LIMIT = "time_limit";
    /** Non évalué : le budget de la correction est épuisé. */
    public static final String BUDGET = "budget";
    /** Le harnais n'a pas pu tourner : relecture de l'enseignant (0 en formatif). */
    public static final String NOT_GRADED = "not_graded";
    /** Incohérence détectée pendant la notation (falsification probable). */
    public static final String TAMPERING = "tampering";
    /** Espace de travail saturé ou modifié par le code soumis. */
    public static final String ENVIRONMENT = "environment";
    /** Code refusé avant l'exécution (détail : le motif, qui ne cite que le code soumis). */
    public static final String REFUSED = "refused";
}
