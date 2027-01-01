package com.moodit.core_service.dto;

/**
 * Verdict d'un harnais renvoyé au front pour une question Code (miroir du type front
 * {@code CodingTestResult}). {@code name} et {@code weight} viennent du Test_Case ; {@code passed}
 * du job d'exécution. Le code du harnais n'est JAMAIS exposé ici.
 *
 * <p>{@code reason} (#116) : raison d'un échec, code fixe de {@code CodeVerdict} (null si réussi ou
 * inconnue) ; {@code reasonDetail} : erreur de compilation du code soumis seul, ou motif d'un
 * refus — jamais le diagnostic brut, qui peut citer le harnais.
 */
public record CodingTestResultDTO(String name, boolean passed, int weight, String reason,
        String reasonDetail) {

    /** Verdict sans raison. */
    public CodingTestResultDTO(String name, boolean passed, int weight) {
        this(name, passed, weight, null, null);
    }
}
