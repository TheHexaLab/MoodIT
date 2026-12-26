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

    public CodeVerificationNeedsReviewException(String reason) {
        this.reason = reason;
    }

    /** Diagnostic d'execution-service (cas, message du compilateur), affiché à l'enseignant. */
    public String getReason() {
        return reason;
    }
}
