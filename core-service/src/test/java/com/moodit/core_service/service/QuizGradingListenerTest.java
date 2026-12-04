package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.same;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.core.task.TaskRejectedException;

/**
 * Aiguillage de la correction (#116) : une tentative avec du code à exécuter (question Code avec
 * harnais et code soumis) part sur le pool du code, une tentative sans rien à exécuter sur le pool
 * rapide. Une tâche refusée par un pool plein abandonne la tentative au lieu de la laisser pending
 * pour toujours ; refusée par un pool arrêté (arrêt de core), elle reste pending et sera reprise au
 * démarrage. Un envoi reçu pendant la correction de la même tentative n'en lance pas une seconde en
 * parallèle : il est rejoué une fois après, sauf interruption ou arrêt.
 */
class QuizGradingListenerTest {

  private QuizService quizService;
  private Executor quickExecutor;
  private Executor codeExecutor;
  private QuizGradingListener listener;

  @BeforeEach
  void setUp() {
    quizService = mock(QuizService.class);
    quickExecutor = mock(Executor.class);
    codeExecutor = mock(Executor.class);
    // Exécution immédiate : on vérifie que la tâche soumise corrige bien la tentative visée.
    doAnswer(inv -> {
          inv.<Runnable>getArgument(0).run();
          return null;
        })
        .when(quickExecutor)
        .execute(any());
    doAnswer(inv -> {
          inv.<Runnable>getArgument(0).run();
          return null;
        })
        .when(codeExecutor)
        .execute(any());
    listener = new QuizGradingListener(quizService, quickExecutor, codeExecutor);
  }

  @Test
  void codeToExecute_gradedOnCodePool() {
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(7, true));

    verify(codeExecutor).execute(any());
    verifyNoInteractions(quickExecutor);
    verify(quizService).gradeAttempt(7);
  }

  @Test
  void nothingToExecute_gradedOnFastPool() {
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(8, false));

    verify(quickExecutor).execute(any());
    verifyNoInteractions(codeExecutor);
    verify(quizService).gradeAttempt(8);
  }

  @Test
  void taskRejected_abandonsAttempt() {
    TaskRejectedException rejected = new TaskRejectedException("file pleine");
    doThrow(rejected).when(codeExecutor).execute(any());

    listener.onAttemptSubmitted(new AttemptSubmittedEvent(9, true));

    verify(quizService).abandonGrading(org.mockito.ArgumentMatchers.eq(9), same(rejected));
    verify(quizService, never()).gradeAttempt(any());
  }

  @Test
  void startup_resumesEachPendingOnItsPool() {
    // Chaque executor note les tentatives corrigées PENDANT qu'il exécute la tâche : on vérifie
    // ainsi quelle tentative part sur quel pool, pas seulement que chacun a servi une fois.
    List<Integer> onCodePool = new ArrayList<>();
    List<Integer> onQuickPool = new ArrayList<>();
    AtomicReference<List<Integer>> runningOn = new AtomicReference<>();
    recordOn(codeExecutor, onCodePool, runningOn);
    recordOn(quickExecutor, onQuickPool, runningOn);
    doAnswer(inv -> runningOn.get().add(inv.getArgument(0)))
        .when(quizService)
        .gradeAttempt(any());
    when(quizService.pendingGradings())
        .thenReturn(List.of(new AttemptSubmittedEvent(11, true), new AttemptSubmittedEvent(12, false)));

    listener.resumePendingGradings();

    assertThat(onCodePool).containsExactly(11);
    assertThat(onQuickPool).containsExactly(12);
  }

  /** Fait exécuter immédiatement les tâches de {@code executor} en les rattachant à {@code ids}. */
  private static void recordOn(
      Executor executor, List<Integer> ids, AtomicReference<List<Integer>> runningOn) {
    doAnswer(inv -> {
          runningOn.set(ids);
          try {
            inv.<Runnable>getArgument(0).run();
          } finally {
            runningOn.set(null);
          }
          return null;
        })
        .when(executor)
        .execute(any());
  }

  @Test
  void startup_resumeRejected_abandonsAttempt() {
    TaskRejectedException rejected = new TaskRejectedException("file pleine");
    doThrow(rejected).when(codeExecutor).execute(any());
    when(quizService.pendingGradings()).thenReturn(List.of(new AttemptSubmittedEvent(13, true)));

    listener.resumePendingGradings();

    verify(quizService).abandonGrading(org.mockito.ArgumentMatchers.eq(13), same(rejected));
  }

  @Test
  @DisplayName("Reprise : une tentative en échec n'empêche ni la suivante ni le démarrage")
  void startup_failingDispatch_othersStillResumed() {
    // 21 : refusée par le pool du code, puis l'abandon lui-même échoue (BD en panne).
    TaskRejectedException rejected = new TaskRejectedException("file pleine");
    doThrow(rejected).when(codeExecutor).execute(any());
    doThrow(new IllegalStateException("BD indisponible"))
        .when(quizService)
        .abandonGrading(org.mockito.ArgumentMatchers.eq(21), same(rejected));
    when(quizService.pendingGradings())
        .thenReturn(List.of(new AttemptSubmittedEvent(21, true), new AttemptSubmittedEvent(22, false)));

    // Rien ne sort du listener : une exception ici ferait échouer le démarrage de core.
    listener.resumePendingGradings();

    verify(quickExecutor).execute(any());
    verify(quizService).gradeAttempt(22);
  }

  @Test
  @DisplayName("Même tentative renvoyée pendant sa correction (reprise au démarrage, relance) → jamais deux passes à la fois, puis UNE seule nouvelle passe à la fin de la première")
  void duplicateDispatch_whileGrading_rerunsOnceAfter() throws Exception {
    // Deux pools réels distincts, reconnus au nom de leur fil : la passe refaite doit partir sur
    // le pool du DERNIER envoi reçu pendant la première passe.
    ExecutorService quickPool = Executors.newSingleThreadExecutor(r -> new Thread(r, "rapide"));
    ExecutorService codePool = Executors.newSingleThreadExecutor(r -> new Thread(r, "code"));
    List<String> pools = java.util.Collections.synchronizedList(new ArrayList<>());
    AtomicInteger running = new AtomicInteger();
    AtomicInteger maxRunning = new AtomicInteger();
    try {
      QuizGradingListener racing = new QuizGradingListener(quizService, quickPool, codePool);
      CountDownLatch started = new CountDownLatch(1);
      CountDownLatch release = new CountDownLatch(1);
      doAnswer(inv -> {
            pools.add(Thread.currentThread().getName());
            maxRunning.accumulateAndGet(running.incrementAndGet(), Math::max);
            try {
              started.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
            } finally {
              running.decrementAndGet();
            }
            return null;
          })
          .when(quizService)
          .gradeAttempt(5);
      when(quizService.pendingGradings()).thenReturn(List.of(new AttemptSubmittedEvent(5, false)));

      racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false));
      assertThat(started.await(10, TimeUnit.SECONDS)).isTrue();
      // Première passe bloquée : la reprise et un second évènement la relisent encore pending.
      racing.resumePendingGradings();
      racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, true));
      // Aucune passe concurrente n'est partie pendant le blocage.
      verify(quizService, times(1)).gradeAttempt(5);
      release.countDown();
      // La passe refaite est planifiée par la première, depuis le pool : attendre qu'elle soit
      // appelée avant d'arrêter le pool (un shutdown immédiat la ferait refuser).
      verify(quizService, org.mockito.Mockito.timeout(10_000).times(2)).gradeAttempt(5);
    } finally {
      quickPool.shutdown();
      codePool.shutdown();
      assertThat(quickPool.awaitTermination(10, TimeUnit.SECONDS)).isTrue();
      assertThat(codePool.awaitTermination(10, TimeUnit.SECONDS)).isTrue();
    }

    // Deux envois pendant la passe → UNE seule passe de plus, jamais en parallèle de la première.
    verify(quizService, times(2)).gradeAttempt(5);
    assertThat(maxRunning.get()).isEqualTo(1);
    // Première passe : (5, false) → pool rapide. Passe refaite : dernier envoi (5, true) → code.
    assertThat(pools).containsExactly("rapide", "code");
    verify(quizService, never()).abandonGrading(any(), any());
  }

  @Test
  @DisplayName("Passe interrompue (arrêt de core) avec un envoi « à refaire » → aucune nouvelle passe, aucun abandon, id libéré")
  void interruptedPass_withRerun_doesNotRerunNorAbandon() throws Exception {
    ExecutorService realPool = Executors.newSingleThreadExecutor();
    try {
      QuizGradingListener racing = new QuizGradingListener(quizService, realPool, realPool);
      CountDownLatch started = new CountDownLatch(1);
      CountDownLatch release = new CountDownLatch(1);
      AtomicInteger calls = new AtomicInteger();
      doAnswer(inv -> {
            if (calls.incrementAndGet() == 1) {
              started.countDown();
              assertThat(release.await(10, TimeUnit.SECONDS)).isTrue();
              // Comme gradeAttempt sur GradingInterruptedException : la passe se termine
              // normalement, le fil reste marqué interrompu (ExecutionClient le remet).
              Thread.currentThread().interrupt();
            }
            return null;
          })
          .when(quizService)
          .gradeAttempt(5);

      racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false));
      assertThat(started.await(10, TimeUnit.SECONDS)).isTrue();
      racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false)); // noté « à refaire »
      release.countDown();
      // Fil unique : la première barrière ne passe qu'une fois la première passe ET son finish
      // terminés ; une passe refaite que finish aurait planifiée est donc déjà en file, mais elle
      // a pu y entrer APRÈS la première barrière. La seconde barrière, soumise ensuite, passe
      // forcément après elle : la vérification qui suit verrait toute passe refaite.
      realPool.submit(() -> {}).get(10, TimeUnit.SECONDS);
      realPool.submit(() -> {}).get(10, TimeUnit.SECONDS);

      verify(quizService, times(1)).gradeAttempt(5);
      verify(quizService, never()).abandonGrading(any(), any());

      // Id libéré : un nouvel envoi repart.
      racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false));
      verify(quizService, org.mockito.Mockito.timeout(10_000).times(2)).gradeAttempt(5);
    } finally {
      realPool.shutdownNow();
      assertThat(realPool.awaitTermination(10, TimeUnit.SECONDS)).isTrue();
    }
  }

  @Test
  @DisplayName("Arrêt réel (shutdownNow) pendant une passe avec un envoi « à refaire » → aucune nouvelle planification, aucun abandon")
  void shutdownNowDuringPass_withRerun_noAbandon() throws Exception {
    // Pool réel enveloppé pour compter les execute : le garde « fil interrompu » de finish doit
    // empêcher toute tentative de planification après l'interruption. Sans lui, la passe refaite
    // serait refusée par le pool arrêté puis absorbée par le garde isShutDown de run (aucun
    // abandon) : seul ce compte le révèle. Le garde isShutDown, lui, est épinglé seul par les
    // tests shutDown*_rejects_noAbandon (pool arrêté sans interruption).
    CountingExecutorService realPool = new CountingExecutorService(Executors.newSingleThreadExecutor());
    QuizGradingListener racing = new QuizGradingListener(quizService, realPool, realPool);
    CountDownLatch started = new CountDownLatch(1);
    doAnswer(inv -> {
          started.countDown();
          try {
            new CountDownLatch(1).await(10, TimeUnit.SECONDS);
          } catch (InterruptedException e) {
            // Comme ExecutionClient : le marqueur est remis, la passe se termine.
            Thread.currentThread().interrupt();
          }
          return null;
        })
        .when(quizService)
        .gradeAttempt(5);

    racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false));
    assertThat(started.await(10, TimeUnit.SECONDS)).isTrue();
    racing.onAttemptSubmitted(new AttemptSubmittedEvent(5, false));
    realPool.shutdownNow();
    assertThat(realPool.awaitTermination(10, TimeUnit.SECONDS)).isTrue();

    // Un seul execute : la première passe. finish (sur le fil interrompu) n'a rien replanifié.
    assertThat(realPool.executeCalls.get()).isEqualTo(1);
    verify(quizService, times(1)).gradeAttempt(5);
    verify(quizService, never()).abandonGrading(any(), any());
  }

  /**
   * ExecutorService qui délègue tout au pool réel en comptant les appels à {@code execute} (y
   * compris ceux que le pool refuse). Reste un ExecutorService : isShutDown le reconnaît.
   */
  private static final class CountingExecutorService
      extends java.util.concurrent.AbstractExecutorService {
    private final ExecutorService delegate;
    final AtomicInteger executeCalls = new AtomicInteger();

    CountingExecutorService(ExecutorService delegate) {
      this.delegate = delegate;
    }

    @Override
    public void execute(Runnable command) {
      executeCalls.incrementAndGet();
      delegate.execute(command);
    }

    @Override
    public void shutdown() {
      delegate.shutdown();
    }

    @Override
    public List<Runnable> shutdownNow() {
      return delegate.shutdownNow();
    }

    @Override
    public boolean isShutdown() {
      return delegate.isShutdown();
    }

    @Override
    public boolean isTerminated() {
      return delegate.isTerminated();
    }

    @Override
    public boolean awaitTermination(long timeout, TimeUnit unit) throws InterruptedException {
      return delegate.awaitTermination(timeout, unit);
    }
  }

  @Test
  @DisplayName("Executor arrêté (shutdown réel) qui refuse un envoi → aucun abandon, la tentative reste pending")
  void shutDownExecutorService_rejects_noAbandon() {
    ExecutorService stopped = Executors.newSingleThreadExecutor();
    stopped.shutdown();
    QuizGradingListener stopping = new QuizGradingListener(quizService, stopped, stopped);

    stopping.onAttemptSubmitted(new AttemptSubmittedEvent(9, false));

    verify(quizService, never()).abandonGrading(any(), any());
    verify(quizService, never()).gradeAttempt(any());
  }

  @Test
  @DisplayName("ThreadPoolTaskExecutor arrêté (beans d'AsyncConfig) qui refuse un envoi → aucun abandon")
  void shutDownTaskExecutor_rejects_noAbandon() {
    org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor stopped =
        new org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor();
    stopped.initialize();
    stopped.shutdown();
    QuizGradingListener stopping = new QuizGradingListener(quizService, stopped, stopped);

    stopping.onAttemptSubmitted(new AttemptSubmittedEvent(10, true));

    verify(quizService, never()).abandonGrading(any(), any());
    verify(quizService, never()).gradeAttempt(any());
  }

  @Test
  @DisplayName("ThreadPoolTaskExecutor ACTIF saturé (bean d'AsyncConfig) qui refuse un envoi → abandon de la tentative")
  void saturatedActiveTaskExecutor_rejects_abandonsAttempt() throws Exception {
    // Pool du code tel que construit en production, réduit à un fil et sans file d'attente : une
    // fois son fil occupé, tout nouvel envoi est refusé alors que le pool est bien en marche.
    org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor saturated =
        (org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor)
            new com.moodit.core_service.AsyncConfig().quizCodeExecutor(1, 0);
    CountDownLatch started = new CountDownLatch(1);
    CountDownLatch release = new CountDownLatch(1);
    try {
      saturated.execute(() -> {
        started.countDown();
        try {
          release.await(10, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
          Thread.currentThread().interrupt();
        }
      });
      assertThat(started.await(10, TimeUnit.SECONDS)).isTrue();
      QuizGradingListener full = new QuizGradingListener(quizService, quickExecutor, saturated);

      full.onAttemptSubmitted(new AttemptSubmittedEvent(14, true));

      // Refus d'un pool actif = file pleine : la tentative est abandonnée, pas laissée pending.
      verify(quizService)
          .abandonGrading(org.mockito.ArgumentMatchers.eq(14), any(TaskRejectedException.class));
      verify(quizService, never()).gradeAttempt(any());
    } finally {
      release.countDown();
      saturated.shutdown();
      assertThat(saturated.getThreadPoolExecutor().awaitTermination(10, TimeUnit.SECONDS)).isTrue();
    }
  }

  @Test
  @DisplayName("ExecutorService ACTIF à file bornée saturé qui refuse un envoi → abandon de la tentative")
  void saturatedActiveExecutorService_rejects_abandonsAttempt() throws Exception {
    // Un fil, aucune file (SynchronousQueue) : le second envoi est refusé par un pool en marche.
    java.util.concurrent.ThreadPoolExecutor saturated =
        new java.util.concurrent.ThreadPoolExecutor(
            1, 1, 0, TimeUnit.SECONDS, new java.util.concurrent.SynchronousQueue<>());
    CountDownLatch started = new CountDownLatch(1);
    CountDownLatch release = new CountDownLatch(1);
    try {
      saturated.execute(() -> {
        started.countDown();
        try {
          release.await(10, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
          Thread.currentThread().interrupt();
        }
      });
      assertThat(started.await(10, TimeUnit.SECONDS)).isTrue();
      QuizGradingListener full = new QuizGradingListener(quizService, saturated, codeExecutor);

      full.onAttemptSubmitted(new AttemptSubmittedEvent(15, false));

      verify(quizService)
          .abandonGrading(
              org.mockito.ArgumentMatchers.eq(15),
              any(java.util.concurrent.RejectedExecutionException.class));
      verify(quizService, never()).gradeAttempt(any());
    } finally {
      release.countDown();
      saturated.shutdown();
      assertThat(saturated.awaitTermination(10, TimeUnit.SECONDS)).isTrue();
    }
  }

  @Test
  @DisplayName("Correction terminée → la même tentative peut repartir (relance de l'enseignant)")
  void dispatchAgain_afterCompletion_runs() {
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(6, false));
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(6, true));

    verify(quizService, times(2)).gradeAttempt(6);
  }

  @Test
  @DisplayName("Tâche refusée par l'executor → l'id est libéré, la tentative peut repartir")
  void dispatchAgain_afterRejection_runs() {
    TaskRejectedException rejected = new TaskRejectedException("file pleine");
    doThrow(rejected)
        .doAnswer(inv -> {
          inv.<Runnable>getArgument(0).run();
          return null;
        })
        .when(codeExecutor)
        .execute(any());

    listener.onAttemptSubmitted(new AttemptSubmittedEvent(7, true));
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(7, true));

    verify(quizService).abandonGrading(org.mockito.ArgumentMatchers.eq(7), same(rejected));
    verify(quizService, times(1)).gradeAttempt(7);
  }

  @Test
  @DisplayName("Correction qui lève dans le pool (abandon en échec, BD en panne) → l'id est libéré, "
      + "la tentative peut repartir")
  void dispatchAgain_afterGradingThrowsInPool_runs() throws Exception {
    // Vrai pool : l'exception sort de la TÂCHE, après que execute() a rendu la main. Seul le
    // finally de la tâche libère alors l'id ; sans lui, la relance serait notée « à refaire »
    // et ne repartirait jamais.
    ExecutorService realPool = Executors.newSingleThreadExecutor();
    try {
      QuizGradingListener racing = new QuizGradingListener(quizService, realPool, realPool);
      doThrow(new IllegalStateException("BD indisponible"))
          .doNothing()
          .when(quizService)
          .gradeAttempt(9);

      racing.onAttemptSubmitted(new AttemptSubmittedEvent(9, false));
      // Barrière : le pool n'a qu'un fil, elle ne passe qu'après la première passe et son finally.
      realPool.submit(() -> {}).get(10, TimeUnit.SECONDS);
      racing.onAttemptSubmitted(new AttemptSubmittedEvent(9, false));

      verify(quizService, org.mockito.Mockito.timeout(10_000).times(2)).gradeAttempt(9);
    } finally {
      realPool.shutdownNow();
    }
  }

  @Test
  @DisplayName("Erreur inattendue de l'executor → l'id est libéré aussi")
  void dispatchAgain_afterUnexpectedExecutorError_runs() {
    doThrow(new IllegalStateException("executor arrêté"))
        .doAnswer(inv -> {
          inv.<Runnable>getArgument(0).run();
          return null;
        })
        .when(quickExecutor)
        .execute(any());

    org.assertj.core.api.Assertions.assertThatThrownBy(
            () -> listener.onAttemptSubmitted(new AttemptSubmittedEvent(8, false)))
        .isInstanceOf(IllegalStateException.class);
    listener.onAttemptSubmitted(new AttemptSubmittedEvent(8, false));

    verify(quizService, times(1)).gradeAttempt(8);
  }

  @Test
  void startup_noPending_nothingScheduled() {
    when(quizService.pendingGradings()).thenReturn(List.of());

    listener.resumePendingGradings();

    verifyNoInteractions(quickExecutor, codeExecutor);
  }

  @Test
  void startup_readFailure_doesNotBlockStartup() {
    when(quizService.pendingGradings()).thenThrow(new IllegalStateException("BD indisponible"));

    listener.resumePendingGradings();

    verifyNoInteractions(quickExecutor, codeExecutor);
  }
}
