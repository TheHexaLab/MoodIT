package com.moodit.execution_service.sandbox;

/**
 * Le harnais d'au moins un cas n'a PAS pu rendre de verdict, sans que ce soit la faute avérée du
 * code soumis (#116) : code soumis qui compile seul mais pas contre l'API de l'énoncé, harnais de
 * l'enseignant qui ne compile pas, extraction refusée, ou cas arrêté par son temps limite (rien
 * ne distingue un code trop lent d'un serveur chargé)… Ni une note (un 0 n'est mis que si le
 * harnais a tourné et rendu faux, ou si le code soumis ne compile pas seul), ni une panne à
 * reprendre : 502 de cause {@code a_revoir}, et core garde la tentative « à revoir » par
 * l'enseignant, avec ce diagnostic. Seul le chemin INTERNE (correction) la lève ; le « Tester »
 * de l'enseignant garde les verdicts et leur message.
 */
public class NeedsReviewException extends SandboxException {

    /**
     * Verdict d'un cas de la notation à revoir : {@code review} = n'a pas pu rendre de verdict
     * (pas tourné, ou arrêté par son temps limite). Tous les cas
     * jugés, pour la sonde de publication de core (#116), qui classe chacun en une seule tâche ;
     * la correction lit le message (premier cas en cause) et, sur un quiz formatif noté 0, la
     * {@code reason} de chaque cas ({@link com.moodit.execution_service.dto.FailureReason}),
     * montrée à l'étudiant.
     */
    public record CaseReview(String name, boolean review, String detail, String reason) {

        /** Cas sans raison pour l'étudiant (sonde, ou raison inconnue). */
        public CaseReview(String name, boolean review, String detail) {
            this(name, review, detail, null);
        }
    }

    private final transient java.util.List<CaseReview> cases;

    public NeedsReviewException(String message) {
        this(message, java.util.List.of());
    }

    public NeedsReviewException(String message, java.util.List<CaseReview> cases) {
        super(message);
        this.cases = java.util.List.copyOf(cases);
    }

    public java.util.List<CaseReview> cases() {
        return cases;
    }
}
