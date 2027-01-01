package com.moodit.core_service.service;

/**
 * Verdict d'UN cas de test de code (#116) : réussi ou non, et la raison d'un échec MONTRÉE À
 * L'ÉTUDIANT — un code fixe, jamais le diagnostic brut d'execution-service, qui peut citer le
 * harnais (les tests sont cachés). {@code reasonDetail} ne porte que l'erreur de compilation du
 * code soumis compilé seul, ou le motif d'un refus de ce code. Un cas réussi n'a pas de raison.
 */
public record CodeVerdict(boolean passed, String reason, String reasonDetail) {

    /** Résultat faux, ou erreur pendant l'exécution. */
    public static final String FAILED = "failed";
    /** Le code soumis ne compile pas. */
    public static final String COMPILE_ERROR = "compile_error";
    /** Arrêté par un signal : plantage, mémoire épuisée. */
    public static final String CRASH = "crash";
    /** Temps limite dépassé. */
    public static final String TIME_LIMIT = "time_limit";
    /** Non évalué : budget de la correction épuisé. */
    public static final String BUDGET = "budget";
    /** Le harnais n'a pas pu tourner : question notée 0 sur un quiz sans relecture (formatif). */
    public static final String NOT_GRADED = "not_graded";
    /** Incohérence détectée pendant la notation (falsification probable). */
    public static final String TAMPERING = "tampering";
    /** Espace de travail saturé ou modifié par le code soumis. */
    public static final String ENVIRONMENT = "environment";
    /** Code refusé avant l'exécution. */
    public static final String REFUSED = "refused";
    /** Noté à la main par l'enseignant. */
    public static final String TEACHER = "teacher";
    /** Aucun code soumis. */
    public static final String NO_CODE = "no_code";

    private static final java.util.Set<String> KNOWN = java.util.Set.of(FAILED, COMPILE_ERROR, CRASH,
            TIME_LIMIT, BUDGET, NOT_GRADED, TAMPERING, ENVIRONMENT, REFUSED, TEACHER, NO_CODE);

    /** Plafond de {@code reasonDetail} (colonne reason_detail, V10). */
    static final int MAX_DETAIL = 2000;

    public CodeVerdict {
        if (passed) {
            reason = null;
            reasonDetail = null;
        } else {
            // Défense en profondeur : une raison inconnue (execution-service d'une autre version)
            // devient la raison générique, et seule une erreur de compilation ou un refus
            // gardent leur texte. NULL reste NULL : verdict antérieur à V10, ou execution-service
            // qui n'en donne pas — le front n'affiche alors aucune raison.
            if (reason != null && !KNOWN.contains(reason)) reason = FAILED;
            if (!COMPILE_ERROR.equals(reason) && !REFUSED.equals(reason)) reasonDetail = null;
            if (reasonDetail != null && reasonDetail.length() > MAX_DETAIL) {
                reasonDetail = reasonDetail.substring(0, MAX_DETAIL);
            }
        }
    }

    /** Cas réussi. */
    public static CodeVerdict pass() {
        return new CodeVerdict(true, null, null);
    }

    /** Cas en échec pour cette raison, sans détail. */
    public static CodeVerdict fail(String reason) {
        return new CodeVerdict(false, reason, null);
    }

    /** Verdict sans raison connue : réussi, ou échec générique. */
    public static CodeVerdict of(boolean passed) {
        return passed ? pass() : fail(FAILED);
    }
}
