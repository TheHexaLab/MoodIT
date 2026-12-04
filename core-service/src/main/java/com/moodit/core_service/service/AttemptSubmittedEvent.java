package com.moodit.core_service.service;

/**
 * Évènement applicatif publié une fois une tentative de quiz PERSISTÉE en statut {@code "pending"}.
 * Un listener transactionnel {@code @AfterCommit} déclenche alors sa correction hors de la requête
 * HTTP (cf. {@link QuizGradingListener}). {@code needsSandbox} : pool du code si au moins une question
 * Code à harnais porte du code soumis (sinon rien n'est exécuté, cf. {@code QuizService#needsSandbox}).
 */
public record AttemptSubmittedEvent(Integer attemptId, boolean needsSandbox) {}
