package com.moodit.core_service.dto;

import java.time.Instant;
import java.util.List;

/**
 * Tentative « à revoir » d'un quiz, vue par l'enseignant (#116, S4) : sa correction a échoué et
 * QuizService l'a gardée (plafond d'échecs sans verdict atteint, ou relance de l'enseignant en
 * échec, ou harnais qui n'a pas pu tourner). {@code noVerdictFailures} = échecs sans verdict de
 * l'étudiant sur ce quiz ; {@code reviewReason} = diagnostic quand un harnais n'a pas pu tourner
 * (null sinon) ; {@code codeQuestions} = ses questions Code, pour la notation manuelle.
 */
public record ReviewAttemptDTO(
        Integer attemptId,
        Integer attemptNo,
        String studentName,
        Instant submittedAt,
        Integer noVerdictFailures,
        String reviewReason,
        List<ReviewCodeQuestionDTO> codeQuestions) {
}
