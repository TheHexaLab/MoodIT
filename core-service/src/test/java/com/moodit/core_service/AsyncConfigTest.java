package com.moodit.core_service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.List;
import java.util.concurrent.Executor;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.springframework.boot.test.context.runner.ApplicationContextRunner;
import org.springframework.context.event.ContextClosedEvent;
import org.springframework.core.io.support.ResourcePropertySource;
import org.springframework.context.support.StaticApplicationContext;
import org.springframework.core.task.TaskRejectedException;
import org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor;

/**
 * Executors de correction des quiz, vérifiés par leur COMPORTEMENT : le pool du code fait tourner
 * autant de corrections simultanées que de fils réglés sans en mettre aucune en file (cœur =
 * maximum), met les suivantes en file, et refuse explicitement au-delà de sa file au lieu de
 * bloquer l'appelant.
 */
class AsyncConfigTest {

  @Test
  void quizExecutor_runsOffTheCallerThread() throws Exception {
    ThreadPoolTaskExecutor executor = (ThreadPoolTaskExecutor) new AsyncConfig().quizExecutor();
    try {
      String threadName =
          CompletableFuture.supplyAsync(() -> Thread.currentThread().getName(), executor)
              .get(5, TimeUnit.SECONDS);
      assertThat(threadName).startsWith("quiz-grade-");
    } finally {
      executor.shutdown();
    }
  }

  @Test
  void quizCodeExecutor_fillsEveryThreadBeforeQueueing_thenRejects() throws Exception {
    ThreadPoolTaskExecutor executor =
        (ThreadPoolTaskExecutor) new AsyncConfig().quizCodeExecutor(3, 2);
    CountDownLatch started = new CountDownLatch(3);
    CountDownLatch release = new CountDownLatch(1);
    CountDownLatch done = new CountDownLatch(5);
    List<String> workers = new CopyOnWriteArrayList<>();
    Runnable blocking =
        () -> {
          workers.add(Thread.currentThread().getName());
          started.countDown();
          try {
            release.await(10, TimeUnit.SECONDS);
          } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
          }
          done.countDown();
        };
    try {
      // Autant de tâches que de fils, et pas une de plus : les 3 démarrent alors que la file est
      // VIDE. Un pool au cœur plus petit que son maximum mettrait les 2e et 3e en file (un
      // ThreadPoolExecutor ne crée de fil au-delà du cœur qu'une fois la file pleine) : seul le
      // réglage cœur = maximum fait tourner les 3 corrections sans attendre.
      for (int i = 0; i < 3; i++) {
        executor.execute(blocking);
      }
      assertThat(started.await(5, TimeUnit.SECONDS)).isTrue();
      assertThat(executor.getThreadPoolExecutor().getQueue()).isEmpty();

      // Les fils occupés, les suivantes attendent dans la file, puis le refus au-delà.
      for (int i = 0; i < 2; i++) {
        executor.execute(blocking);
      }
      assertThat(executor.getThreadPoolExecutor().getQueue()).hasSize(2);
      assertThatThrownBy(() -> executor.execute(() -> {}))
          .isInstanceOf(TaskRejectedException.class);

      release.countDown();
      assertThat(done.await(10, TimeUnit.SECONDS)).isTrue();
      assertThat(workers).allSatisfy(name -> assertThat(name).startsWith("quiz-code-grade-"));
      assertThat(workers.stream().distinct().count()).isEqualTo(3);
    } finally {
      release.countDown();
      executor.shutdown();
    }
  }

  /**
   * Rejoue sur l'executor le début de la fermeture de SON contexte, dans l'ordre de Spring :
   * {@link ContextClosedEvent}, puis arrêt coordonné de la phase de cycle de vie
   * ({@code stop(callback)}, avant la destruction des beans). Rend le signal de fin de cet arrêt.
   */
  private static CountDownLatch closeContextOf(ThreadPoolTaskExecutor executor) {
    StaticApplicationContext context = new StaticApplicationContext();
    executor.setApplicationContext(context);
    executor.onApplicationEvent(new ContextClosedEvent(context));
    CountDownLatch stopped = new CountDownLatch(1);
    executor.stop(stopped::countDown);
    return stopped;
  }

  /** Occupe un fil de l'executor jusqu'à {@code release} ; rend quand la tâche a démarré. */
  private static void occupyOneThread(ThreadPoolTaskExecutor executor, CountDownLatch release)
      throws InterruptedException {
    CountDownLatch started = new CountDownLatch(1);
    executor.execute(
        () -> {
          started.countDown();
          try {
            release.await(10, TimeUnit.SECONDS);
          } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
          }
        });
    assertThat(started.await(5, TimeUnit.SECONDS)).isTrue();
  }

  @Test
  void executors_keepRunningUntilDestroyed() throws Exception {
    // Fermeture du contexte pendant une correction : l'arrêt coordonné du cycle de vie n'attend
    // pas la fin de la correction (plusieurs dizaines de minutes, cf. ExecutionClient#readTimeoutMs), l'executor reste actif et accepte puis
    // exécute encore une soumission (ou une relance) qui commit pendant l'arrêt gracieux du
    // serveur web. La correction en cours sera interrompue à la destruction et restera pending
    // pour la reprise au démarrage.
    for (Executor e : List.of(new AsyncConfig().quizExecutor(), new AsyncConfig().quizCodeExecutor(1, 1))) {
      ThreadPoolTaskExecutor executor = (ThreadPoolTaskExecutor) e;
      CountDownLatch release = new CountDownLatch(1);
      try {
        occupyOneThread(executor, release);
        CountDownLatch stopped = closeContextOf(executor);
        assertThat(stopped.await(1, TimeUnit.SECONDS)).isTrue();
        assertThat(executor.isRunning()).isTrue();

        CountDownLatch ran = new CountDownLatch(1);
        executor.execute(ran::countDown);
        release.countDown();
        assertThat(ran.await(5, TimeUnit.SECONDS)).isTrue();
      } finally {
        release.countDown();
        executor.shutdown();
      }
    }
  }

  @Test
  void defaultExecutor_stopWaitsForRunningTasks() throws Exception {
    // Témoin, qui rend le test précédent discriminant : sans acceptUntilDestroyed, l'executor
    // se met en pause à l'arrêt du cycle de vie et cet arrêt attend la fin des tâches en cours.
    ThreadPoolTaskExecutor executor = new ThreadPoolTaskExecutor();
    executor.initialize();
    CountDownLatch release = new CountDownLatch(1);
    try {
      occupyOneThread(executor, release);
      CountDownLatch stopped = closeContextOf(executor);
      assertThat(stopped.await(300, TimeUnit.MILLISECONDS)).isFalse();
      assertThat(executor.isRunning()).isFalse();
      release.countDown();
      assertThat(stopped.await(5, TimeUnit.SECONDS)).isTrue();
    } finally {
      release.countDown();
      executor.shutdown();
    }
  }

  @Test
  @DisplayName("Démarré par Spring, le pool du code suit QUIZ_CODE_GRADING_THREADS et QUIZ_CODE_GRADING_QUEUE")
  void springWiring_codeExecutorFollowsEnvironmentVariables() {
    // Les autres tests appellent quizCodeExecutor(threads, file) à la main : une faute dans la
    // clé d'un @Value ou dans le nom d'une variable d'application.properties passerait inaperçue,
    // et le pool retomberait en silence sur ses défauts (3 fils, 500 places). Contexte minimal
    // autour d'AsyncConfig, avec le VRAI application.properties de core (sans ConfigData : ni
    // .env local, ni profil) ; les valeurs, DIFFÉRENTES des défauts, tiennent lieu de variables
    // d'environnement.
    new ApplicationContextRunner()
        .withInitializer(
            context -> {
              try {
                context
                    .getEnvironment()
                    .getPropertySources()
                    .addLast(new ResourcePropertySource("classpath:application.properties"));
              } catch (IOException e) {
                throw new UncheckedIOException(e);
              }
            })
        .withUserConfiguration(AsyncConfig.class)
        .withPropertyValues("QUIZ_CODE_GRADING_THREADS=7", "QUIZ_CODE_GRADING_QUEUE=42")
        .run(
            context -> {
              assertThat(context).hasNotFailed();
              ThreadPoolTaskExecutor code =
                  context.getBean("quizCodeExecutor", ThreadPoolTaskExecutor.class);
              assertThat(code.getCorePoolSize()).isEqualTo(7);
              assertThat(code.getMaxPoolSize()).isEqualTo(7);
              assertThat(code.getQueueCapacity()).isEqualTo(42);
              // Le pool sans code à exécuter (quizExecutor) n'est pas réglable : ces variables ne le touchent pas.
              ThreadPoolTaskExecutor plain =
                  context.getBean("quizExecutor", ThreadPoolTaskExecutor.class);
              assertThat(plain.getCorePoolSize()).isEqualTo(2);
              assertThat(plain.getMaxPoolSize()).isEqualTo(4);
              assertThat(plain.getQueueCapacity()).isEqualTo(100);
            });
  }

  @Test
  void quizCodeExecutor_invalidSetting_failsAtStartup() {
    assertThatThrownBy(() -> new AsyncConfig().quizCodeExecutor(0, 10))
        .isInstanceOf(IllegalArgumentException.class);
    assertThatThrownBy(() -> new AsyncConfig().quizCodeExecutor(2, -1))
        .isInstanceOf(IllegalArgumentException.class);
    // Bornes exactes acceptées : un fil, file vide (passage direct).
    ThreadPoolTaskExecutor minimal = (ThreadPoolTaskExecutor) new AsyncConfig().quizCodeExecutor(1, 0);
    try {
      assertThat(minimal.getCorePoolSize()).isEqualTo(1);
      assertThat(minimal.getQueueCapacity()).isZero();
    } finally {
      minimal.shutdown();
    }
  }
}
