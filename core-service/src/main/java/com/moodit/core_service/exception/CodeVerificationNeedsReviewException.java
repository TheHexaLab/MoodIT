package com.moodit.core_service.exception;

/**
 * Un harnais n'a PAS pu tourner sans faute avérée du code soumis : execution-service a répondu 502
 * de cause {@code a_revoir} (#116 — code soumis qui compile seul mais pas contre l'API de
 * l'énoncé, harnais de l'enseignant qui ne compile pas…). Ni une note — un 0 n'est mis que si le
 * harnais a tourné et rendu faux — ni une panne à reprendre : la tentative est gardée « à revoir »
 * tout de suite, avec ce diagnostic pour l'enseignant, qui relance la correction ou note à la main.
 */
public class CodeVerificationNeedsReviewException extends CodeVerificationUnavailableException {
    private final String reason;
    private final java.util.Map<Integer, java.util.Map<Integer, Boolean>> gradedVerdicts;

    public CodeVerificationNeedsReviewException(String reason) {
        this(reason, java.util.Map.of());
    }

    /**
     * {@code gradedVerdicts} : verdicts des AUTRES questions Code de la tentative, corrigées
     * normalement (questionId → testCaseId → réussi). Ils sont gardés avec la tentative à revoir :
     * l'enseignant ne note à la main que les questions bloquées.
     */
    public CodeVerificationNeedsReviewException(String reason,
            java.util.Map<Integer, java.util.Map<Integer, Boolean>> gradedVerdicts) {
        this.reason = reason;
        this.gradedVerdicts = java.util.Map.copyOf(gradedVerdicts);
    }

    /** Diagnostic d'execution-service (cas, message du compilateur), affiché à l'enseignant. */
    public String getReason() {
        return reason;
    }

    /** Verdicts des questions Code corrigées normalement, à garder (vide si aucune). */
    public java.util.Map<Integer, java.util.Map<Integer, Boolean>> getGradedVerdicts() {
        return gradedVerdicts;
    }
}
