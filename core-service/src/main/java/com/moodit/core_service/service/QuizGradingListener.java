package com.moodit.core_service.service;

import java.util.List;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.RejectedExecutionException;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.scheduling.concurrent.ThreadPoolTaskExecutor;
import org.springframework.stereotype.Component;
import org.springframework.transaction.event.TransactionPhase;
import org.springframework.transaction.event.TransactionalEventListener;

/**
 * Déclenche la correction ASYNCHRONE d'une tentative de quiz.
 *
 * <p>{@link TransactionalEventListener} en phase {@code AFTER_COMMIT} : la correction ne démarre
 * qu'une fois la tentative {@code "pending"} RÉELLEMENT committée (visible du job qui la relit).
 * Elle part ensuite sur l'un des deux executors de {@code AsyncConfig}, hors du thread de la
 * requête HTTP et hors de toute transaction : {@code quizCodeExecutor} si au moins une question
 * Code à harnais porte du code soumis, {@code quizExecutor} sinon (rien n'est exécuté, cf.
 * {@code QuizService#needsSandbox}), pour qu'un quiz à choix
 * ne patiente jamais derrière des
 * corrections compilées de plusieurs minutes. Bean SÉPARÉ de {@link QuizService} : la correction
 * passe par le proxy Spring.
 *
 * <p>Si l'executor refuse la tâche (file pleine), la tentative est abandonnée tout de suite
 * (QuizService#abandonGrading : supprimée, ou gardée « à revoir » selon les règles de failGrading —
 * relance par l'enseignant, ou plafond atteint sur un échec sans verdict ou sur un quiz sans reprise ;
 * {@code quiz:attempt-failed} poussé) : sans cela elle resterait {@code "pending"} pour toujours et l'index {@code uq_attempt_pending} bloquerait toute resoumission.
 * Un refus d'executor ARRÊTÉ (arrêt de core) n'abandonne rien : la tentative reste pending, et la
 * reprise au démarrage la corrige.
 *
 * <p>Les files des executors vivent en mémoire : un arrêt de core perd les corrections en attente
 * ou en cours. Au démarrage, les tentatives restées {@code "pending"} en BD sont donc remises en
 * correction, par le même aiguillage qu'une soumission.
 *
 * <p>Course au démarrage : Tomcat accepte des requêtes AVANT {@link ApplicationReadyEvent}. Une
 * tentative soumise dans cet intervalle part en correction après son commit, puis la reprise la
 * relit encore {@code "pending"} et la renvoie. Deux passes concurrentes : si l'une échoue (503,
 * 502) avant que l'autre finalise, failGrading supprime la tentative ou la met « à revoir » (en
 * comptant parfois un échec sans verdict à tort), et la correction valide de l'autre est perdue.
 * Les ids en cours de correction sont donc dédupliqués ({@code inFlight}) : un second envoi de la
 * même tentative ne lance pas de passe concurrente, mais il n'est pas perdu non plus. Il est noté
 * « à refaire », et une seule nouvelle passe part quand la première se termine. Sans cela, une
 * relance de l'enseignant arrivée entre le commit « à revoir » de failGrading et la fin de la
 * tâche serait ignorée, et la tentative resterait {@code "pending"} jusqu'au redémarrage suivant.
 * Une passe refaite sur une tentative déjà finalisée est sans effet : la correction ne reprend
 * qu'une tentative {@code "pending"}. Toute correction passe par {@code dispatch} (soumission,
 * relance de l'enseignant par le même évènement, reprise), donc toutes sont couvertes. La
 * déduplication est locale à l'instance, comme les files des executors.
 */
@Slf4j
@Component
public class QuizGradingListener {

  private final QuizService quizService;
  private final Executor quizExecutor;
  private final Executor quizCodeExecutor;

  /**
   * Tentatives en cours de correction (planifiées ou en exécution), pour n'en lancer qu'UNE passe
   * à la fois par tentative. Voir la course au démarrage dans la javadoc de la classe. L'état « en
   * cours » et la demande « à refaire » vivent dans la MÊME entrée, modifiée par {@code compute} :
   * une demande ne peut pas être enregistrée après la libération de l'id sans être vue.
   */
  private final ConcurrentHashMap<Integer, InFlight> inFlight = new ConcurrentHashMap<>();

  /**
   * Entrée d'une tentative en cours de correction. {@code rerun} est le dernier envoi reçu pendant
   * la passe (son aiguillage peut différer), {@code null} si aucun.
   */
  private record InFlight(AttemptSubmittedEvent rerun) {}

  public QuizGradingListener(
      QuizService quizService,
      @Qualifier("quizExecutor") Executor quizExecutor,
      @Qualifier("quizCodeExecutor") Executor quizCodeExecutor) {
    this.quizService = quizService;
    this.quizExecutor = quizExecutor;
    this.quizCodeExecutor = quizCodeExecutor;
  }

  @TransactionalEventListener(phase = TransactionPhase.AFTER_COMMIT)
  public void onAttemptSubmitted(AttemptSubmittedEvent event) {
    dispatch(event);
  }

  /**
   * Reprend les corrections perdues par l'arrêt précédent de core. Une erreur de lecture est
   * journalisée sans empêcher le démarrage : les tentatives seront reprises au suivant. De même,
   * l'échec d'une tentative est journalisé et n'empêche pas la reprise des autres.
   */
  @EventListener(ApplicationReadyEvent.class)
  public void resumePendingGradings() {
    List<AttemptSubmittedEvent> pending;
    try {
      pending = quizService.pendingGradings();
    } catch (RuntimeException e) {
      log.error("Reprise des corrections pending impossible au démarrage", e);
      return;
    }
    if (pending.isEmpty()) {
      return;
    }
    log.warn("{} tentative(s) pending reprise(s) au démarrage", pending.size());
    for (AttemptSubmittedEvent event : pending) {
      // Une tentative en échec (abandon impossible : BD en panne, par exemple) ne doit ni priver
      // les suivantes de leur reprise, ni faire échouer le démarrage de core : elle reste
      // pending et sera reprise au démarrage suivant.
      try {
        dispatch(event);
      } catch (RuntimeException e) {
        log.error("Reprise de la tentative {} impossible au démarrage", event.attemptId(), e);
      }
    }
  }

  /**
   * Envoie la tentative en correction. Si elle y est déjà (cf. {@link #inFlight}), aucune passe
   * concurrente ne part : l'envoi est noté « à refaire » et repartira à la fin de la passe en
   * cours (cf. {@link #finish}).
   */
  private void dispatch(AttemptSubmittedEvent event) {
    Integer attemptId = event.attemptId();
    boolean[] first = {false};
    inFlight.compute(attemptId, (id, current) -> {
      if (current == null) {
        first[0] = true;
        return new InFlight(null);
      }
      return new InFlight(event);
    });
    if (!first[0]) {
      log.info("Tentative {} déjà en correction : nouvelle passe à sa fin", attemptId);
      return;
    }
    run(event);
  }

  /**
   * Planifie une passe pour une tentative déjà marquée en cours. {@link #finish} est appelé à la fin
   * de la tâche, quelle qu'en soit l'issue, ou ici si la tâche n'a jamais été planifiée (refusée,
   * après l'abandon, ou erreur inattendue de l'executor).
   */
  private void run(AttemptSubmittedEvent event) {
    Integer attemptId = event.attemptId();
    Executor executor = event.needsSandbox() ? quizCodeExecutor : quizExecutor;
    boolean scheduled = false;
    try {
      executor.execute(() -> {
        try {
          quizService.gradeAttempt(attemptId);
        } finally {
          finish(attemptId);
        }
      });
      scheduled = true;
    } catch (RejectedExecutionException e) {
      if (isShutDown(executor)) {
        // Refus d'un executor ARRÊTÉ (arrêt de core), pas d'une file pleine : rien n'a été corrigé,
        // la tentative reste pending et la reprise au démarrage la corrigera. L'abandonner la
        // supprimerait, ou la mettrait « à revoir », sans correction.
        log.warn("Tentative {} non planifiée, executor arrêté : reprise au démarrage", attemptId);
      } else {
        quizService.abandonGrading(attemptId, e);
      }
    } finally {
      if (!scheduled) {
        finish(attemptId);
      }
    }
  }

  /**
   * L'executor est-il arrêté ? Les deux beans de {@code AsyncConfig} sont des
   * {@link ThreadPoolTaskExecutor} ; un {@link ExecutorService} est aussi reconnu. Tout autre
   * executor est supposé actif : son refus reste traité comme une file pleine. Appelée seulement
   * après un refus : un {@link ThreadPoolTaskExecutor} non initialisé ne refuse pas, son
   * {@code execute} lève déjà {@link IllegalStateException} (qui remonte de {@code run}), donc
   * {@code getThreadPoolExecutor()} est ici toujours disponible, même après l'arrêt.
   */
  private static boolean isShutDown(Executor executor) {
    if (executor instanceof ThreadPoolTaskExecutor taskExecutor) {
      return taskExecutor.getThreadPoolExecutor().isShutdown();
    }
    return executor instanceof ExecutorService service && service.isShutdown();
  }

  /**
   * Fin d'une passe : libère l'id, ou, si un envoi est arrivé pendant la passe, le garde en cours et
   * relance une passe (une seule, quel que soit le nombre d'envois reçus). La décision se prend
   * dans le même {@code compute} que l'enregistrement d'une demande : aucune ne peut se perdre.
   *
   * <p>Exception : un fil INTERROMPU (arrêt de core, {@code shutdownNow} ; la passe s'est terminée
   * sur {@code GradingInterruptedException}) ne relance rien. L'id est libéré et la tentative reste
   * pending pour la reprise au démarrage : l'executor arrêté refuserait la nouvelle passe.
   */
  private void finish(Integer attemptId) {
    boolean stopping = Thread.currentThread().isInterrupted();
    AttemptSubmittedEvent[] rerun = {null};
    inFlight.compute(attemptId, (id, current) -> {
      if (current == null || current.rerun() == null || stopping) {
        return null;
      }
      rerun[0] = current.rerun();
      return new InFlight(null);
    });
    if (rerun[0] != null) {
      log.info("Tentative {} renvoyée pendant sa correction : nouvelle passe", attemptId);
      run(rerun[0]);
    }
  }
}
