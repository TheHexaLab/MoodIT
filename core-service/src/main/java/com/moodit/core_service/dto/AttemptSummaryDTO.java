package com.moodit.core_service.dto;

import lombok.AllArgsConstructor;
import lombok.Data;
import lombok.NoArgsConstructor;
import lombok.experimental.SuperBuilder;

import java.time.Instant;

/** Résumé d'une tentative de quiz (pour l'historique côté étudiant). */
@Data
@SuperBuilder
@NoArgsConstructor
@AllArgsConstructor
public class AttemptSummaryDTO {
    private Integer id;
    private Integer attemptNo;
    private Double earned;
    private Double max;
    private Instant submittedAt;
    /**
     * {@code "done"} (corrigée) ou {@code "review"} : la correction a échoué et la tentative
     * attend l'enseignant, qui peut la relancer — relance en cours comprise (#116, S4) ;
     * {@code earned} vaut alors {@code null}, aucun verdict n'existant.
     */
    private String status;
    /**
     * Tentative à revoir (#116) : ids des questions Code qui attendent l'enseignant, dans l'ordre
     * du quiz — les autres gardent leur correction automatique. {@code null} pour une tentative
     * corrigée.
     */
    private java.util.List<Integer> reviewQuestionIds;

    /** Résumé sans questions à revoir (tentative corrigée). */
    public AttemptSummaryDTO(Integer id, Integer attemptNo, Double earned, Double max,
            Instant submittedAt, String status) {
        this(id, attemptNo, earned, max, submittedAt, status, null);
    }
}
