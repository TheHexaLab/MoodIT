package com.moodit.core_service.dto;

import java.util.List;

/**
 * Question Code d'une tentative « à revoir », pour la notation MANUELLE par l'enseignant (#116) :
 * le code soumis et les cas de test à cocher réussis ou non.
 */
public record ReviewCodeQuestionDTO(
        Integer questionId,
        /** Position dans le quiz (1, 2…) : la même que « Question N » du diagnostic. */
        Integer position,
        String prompt,
        String language,
        String code,
        List<TestCase> testCases) {

    /** Cas de test d'une question, avec sa pondération. */
    public record TestCase(Integer testCaseId, String name, Integer weight) {
    }
}
