package com.moodit.core_service.dto;

import jakarta.validation.constraints.NotNull;
import java.util.Map;

/**
 * Notation MANUELLE d'une tentative « à revoir » (#116) : verdict par cas de test (id du cas →
 * réussi). Un cas absent de la carte est non réussi ; une carte vide met donc 0 partout.
 */
public record ManualGradeRequest(@NotNull Map<Integer, Boolean> verdicts) {
}
