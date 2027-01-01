package com.moodit.core_service.model;

import jakarta.persistence.*;
import lombok.AllArgsConstructor;
import lombok.Builder;
import lombok.Data;
import lombok.NoArgsConstructor;

import java.time.LocalDateTime;
import java.util.List;

@Entity
@Data
@Builder
@NoArgsConstructor
@AllArgsConstructor
@Table(name = "quiz")
public class Quiz {

    @Id
    @GeneratedValue(strategy = GenerationType.IDENTITY)
    private Integer id;

    @Column(nullable = false, length = 128)
    private String title;

    @Column(name = "is_daily", nullable = false)
    private Boolean isDaily;

    @Column(name = "is_published", nullable = false)
    private Boolean isPublished;

    /** L'étudiant peut-il refaire le quiz (tentatives multiples) ? */
    @Column(name = "allow_retry", nullable = false)
    private Boolean allowRetry;

    /**
     * Relecture par l'enseignant d'une question Code qui n'a pas pu être corrigée (#116) : vrai,
     * la tentative est gardée « à revoir » ; faux (quiz formatif), la question vaut 0.
     */
    @Builder.Default
    @Column(name = "manual_review", nullable = false)
    private Boolean manualReview = Boolean.TRUE;

    /** Ordre d'affichage dans la section Quiz du cours (cf. db/migration, Quiz.position). */
    @Column(nullable = false)
    private Integer position;

    @Column(name = "created_at", nullable = false)
    private LocalDateTime createdAt;

    @ManyToOne
    @JoinColumn(name = "course_id", nullable = false)
    private Course course;

    @OneToMany(mappedBy = "quiz", cascade = CascadeType.ALL, orphanRemoval = true)
    private List<Question> questions;
}
