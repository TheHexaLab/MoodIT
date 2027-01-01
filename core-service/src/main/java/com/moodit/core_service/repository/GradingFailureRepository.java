package com.moodit.core_service.repository;

import com.moodit.core_service.model.GradingFailure;
import java.time.LocalDateTime;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Modifying;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;
import org.springframework.stereotype.Repository;

/**
 * Échecs de correction sans verdict, par (quiz, étudiant) — #116, S4.
 *
 * <p>Écritures en requêtes directes, sans passer par une entité chargée : une notation manuelle
 * (qui remet le compte à zéro) peut croiser la correction d'une autre tentative du même
 * étudiant. Supprimer ou mettre à jour une entité chargée exige d'Hibernate qu'exactement une
 * ligne soit touchée : la ligne effacée entre-temps par l'autre transaction faisait échouer
 * celle-ci (« expected row count 1 but was 0 »).
 */
@Repository
public interface GradingFailureRepository extends JpaRepository<GradingFailure, GradingFailure.Key> {

    /** Remet le compte à zéro ; sans effet (et sans erreur) si la ligne n'existe plus. */
    @Modifying
    @Query("delete from GradingFailure g where g.quizId = :quizId and g.userId = :userId")
    int resetFor(@Param("quizId") Integer quizId, @Param("userId") Integer userId);

    /** Compte un échec de plus ; → nombre de lignes touchées (0 : pas encore de compte). */
    @Modifying
    @Query("update GradingFailure g set g.noVerdictCount = g.noVerdictCount + 1, g.lastFailureAt = :at"
            + " where g.quizId = :quizId and g.userId = :userId")
    int incrementFor(@Param("quizId") Integer quizId, @Param("userId") Integer userId,
            @Param("at") LocalDateTime at);

    /** Premier échec compté. */
    @Modifying
    @Query("insert into GradingFailure (quizId, userId, noVerdictCount, lastFailureAt)"
            + " values (:quizId, :userId, 1, :at)")
    int insertFirst(@Param("quizId") Integer quizId, @Param("userId") Integer userId,
            @Param("at") LocalDateTime at);
}
