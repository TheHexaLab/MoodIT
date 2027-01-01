package com.moodit.execution_service.dto;

/**
 * Verdict d'un harnais. {@code passed} = le harnais a rendu vrai, prouvé par le nonce du cas (une
 * simple sortie 0 ne suffit pas).
 * {@code detail} porte un message utile en cas d'échec (erreur de compilation, stderr, timeout) —
 * précieux pour le prof qui met au point son harnais ; à ne PAS exposer à l'étudiant en passation.
 * {@code reason} (#116) est, elle, montrée à l'étudiant : un code FIXE de {@link FailureReason}
 * (null si le cas a réussi), jamais le détail brut, qui peut citer le harnais (tests cachés).
 * {@code reasonDetail} ne porte que l'erreur de compilation du code soumis SEUL (compilés), qui
 * ne contient que lui, ou le motif d'un refus ({@code refused} : octet nul, marqueur ou nom
 * réservé), qui ne cite que le code soumis. Miroir du type front {@code CodingTestResult} (name/passed/weight).
 */
public record TestResult(String name, int weight, boolean passed, String detail, String reason,
        String reasonDetail) {

    /** Verdict sans raison (posée ensuite par l'appelant, cf. {@link #withReason}). */
    public TestResult(String name, int weight, boolean passed, String detail) {
        this(name, weight, passed, detail, null, null);
    }

    /** Ce verdict avec sa raison pour l'étudiant ; un cas réussi n'en a jamais. */
    public TestResult withReason(String reason, String reasonDetail) {
        return passed ? new TestResult(name, weight, true, detail, null, null)
                : new TestResult(name, weight, false, detail, reason, reasonDetail);
    }
}
