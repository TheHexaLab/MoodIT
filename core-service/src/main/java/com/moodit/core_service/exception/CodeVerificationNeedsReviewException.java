package com.moodit.core_service.exception;

import com.moodit.core_service.service.CodeVerdict;

/**
 * Un harnais n'a PAS pu tourner sans faute avérée du code soumis : execution-service a répondu 502
 * de cause {@code a_revoir} (#116 — code soumis qui compile seul mais pas contre l'API de
 * l'énoncé, harnais de l'enseignant qui ne compile pas…). Ni une note — un 0 n'est mis que si le
 * harnais a tourné et rendu faux — ni une panne à reprendre : la tentative est gardée « à revoir »
 * tout de suite, avec ce diagnostic pour l'enseignant, qui relance la correction ou note à la main.
 */
public class CodeVerificationNeedsReviewException extends CodeVerificationUnavailableException {
    private final String reason;
    private final java.util.Map<Integer, java.util.Map<Integer, CodeVerdict>> gradedVerdicts;

    private final java.util.List<String> caseReasons;

    public CodeVerificationNeedsReviewException(String reason) {
        this(reason, java.util.Map.of());
    }

    /**
     * {@code caseReasons} : raison de chaque cas de la question, dans l'ordre des harnais (null
     * pour un cas réussi), lue dans le 502 d'execution-service. Montrée à l'étudiant quand un quiz
     * sans relecture note la question 0 ; vide si execution-service ne l'a pas fournie.
     */
    public CodeVerificationNeedsReviewException(String reason, java.util.List<String> caseReasons) {
        this.reason = reason;
        this.gradedVerdicts = java.util.Map.of();
        this.caseReasons = java.util.Collections.unmodifiableList(new java.util.ArrayList<>(caseReasons));
    }

    /**
     * {@code gradedVerdicts} : verdicts des AUTRES questions Code de la tentative, corrigées
     * normalement (questionId → testCaseId → verdict). Ils sont gardés avec la tentative à revoir :
     * l'enseignant ne note à la main que les questions bloquées.
     */
    public CodeVerificationNeedsReviewException(String reason,
            java.util.Map<Integer, java.util.Map<Integer, CodeVerdict>> gradedVerdicts) {
        this.reason = reason;
        this.gradedVerdicts = java.util.Map.copyOf(gradedVerdicts);
        this.caseReasons = java.util.List.of();
    }

    /** Diagnostic d'execution-service (cas, message du compilateur), affiché à l'enseignant. */
    public String getReason() {
        return reason;
    }

    /** Raison de chaque cas (ordre des harnais, null = réussi) ; vide si inconnue. */
    public java.util.List<String> getCaseReasons() {
        return caseReasons;
    }

    /** Verdicts des questions Code corrigées normalement, à garder (vide si aucune). */
    public java.util.Map<Integer, java.util.Map<Integer, CodeVerdict>> getGradedVerdicts() {
        return gradedVerdicts;
    }
}
