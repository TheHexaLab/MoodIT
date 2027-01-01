package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.exception.CodeVerificationUnavailableException;
import com.moodit.core_service.exception.HarnessCheckUnavailableException;
import com.moodit.core_service.exception.InvalidQuizException;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

/** Publication refusée sur un harnais prouvé cassé (#116), jamais sur une sonde sans preuve. */
class QuizHarnessGuardTest {

    private static final String BROKEN = "Le harnais ne compile pas contre le code soumis :\n"
            + "noteur.c:3:1: error: expected ';'";
    private static final String START = "int f(int x) { return x; }";
    private static final String USER = "prof@test.ca";

    private final QuizService quizService = mock(QuizService.class);
    private final ExecutionClient client = mock(ExecutionClient.class);
    private final AtomicLong now = new AtomicLong(1_000_000);
    private final ExecutorService executor = Executors.newVirtualThreadPerTaskExecutor();
    /** Attente courte : une sonde bloquée rend vite le 503 « en cours ». */
    private final QuizHarnessGuard guard = new QuizHarnessGuard(quizService, client, executor, 300, now::get);
    private final QuizDetailDTO dto = QuizDetailDTO.builder().isPublished(true).build();

    @AfterEach
    void stop() {
        guard.shutdown();
    }

    private static ExecutionClient.Harness harness(String name) {
        return new ExecutionClient.Harness(name, "return f(1) == 1;", 1);
    }

    private void tasks(QuizService.HarnessProbeTask... tasks) {
        when(quizService.harnessProbeTasks(7, dto)).thenReturn(List.of(tasks));
    }

    private static QuizService.HarnessProbeTask task(int position, ExecutionClient.Harness... harnesses) {
        return new QuizService.HarnessProbeTask(position, "C", START, 2000, List.of(harnesses));
    }

    @BeforeEach
    void noTasksByDefault() {
        when(quizService.harnessProbeTasks(any(), any())).thenReturn(List.of());
    }

    @Test
    @DisplayName("Aucune question à sonder → aucun appel au service d'exécution")
    void rienASonder() {
        guard.requirePublishable(7, dto, USER);
        verify(client, never()).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Harnais qui tournent (même faux), cas à revoir sans preuve, sans verdict → acceptée, UNE tâche par question")
    void sansPreuve_accepte() {
        tasks(task(1, harness("a"), harness("b")), task(2, harness("c")));
        when(client.probe(eq("C"), eq(START), any(), eq(2000), anyLong())).thenReturn(List.of(
                new ExecutionClient.CaseVerdict("a", true, null),
                new ExecutionClient.CaseVerdict("b", false, "Le harnais a renvoyé faux")))
                .thenReturn(List.of());
        assertThatCode(() -> guard.requirePublishable(7, dto, USER)).doesNotThrowAnyException();
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Diagnostic du compilateur (même au 2e cas jugé) → 400 qui nomme la question et le cas")
    void harnaisCasse_refuse() {
        tasks(task(3, harness("a"), harness("b")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of(
                new ExecutionClient.CaseVerdict("a", false, "API absente"),
                new ExecutionClient.CaseVerdict("b", false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(InvalidQuizException.class)
                .hasMessageStartingWith("Question 3, cas « b » : ")
                .hasMessageContaining("expected ';'");
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Cas en cause sans nom (raison non rattachable) → refus au niveau de la question")
    void casSansNom() {
        tasks(task(1, harness("x")));
        when(client.probe(any(), any(), any(), any(), anyLong()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict(null, false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(InvalidQuizException.class).hasMessageStartingWith("Question 1 : ");
    }

    @Test
    @DisplayName("Service d'exécution indisponible → 503 « impossible », aucune autre question sondée, rien gardé")
    void indisponible_503() {
        tasks(task(1, harness("a")), task(2, harness("b")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenThrow(new CodeVerificationUnavailableException());
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
        // L'échec n'est pas gardé : le nouvel essai sonde de nouveau.
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Sonde de fond : sans plafond de lecture côté core (le budget du serveur seul)")
    void sondeSansPlafond() {
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
        guard.requirePublishable(7, dto, USER);
        verify(client).probe(eq("C"), eq(START), any(), eq(2000), eq(Long.MAX_VALUE));
    }

    @Test
    @DisplayName("Résultats gardés par contenu : pas resondé, sauf contenu changé ou résultat expiré ; un refus aussi")
    void resultatsGardes() {
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
        guard.requirePublishable(7, dto, USER);
        guard.requirePublishable(7, dto, "autre@test.ca");
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
        // Contenu changé : sondé.
        when(quizService.harnessProbeTasks(7, dto)).thenReturn(List.of(
                new QuizService.HarnessProbeTask(1, "C", START + " ", 2000, List.of(harness("a")))));
        guard.requirePublishable(7, dto, USER);
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
        // Expiré : sondé de nouveau.
        now.addAndGet(QuizHarnessGuard.RESULT_TTL_MS);
        guard.requirePublishable(7, dto, USER);
        verify(client, times(3)).probe(any(), any(), any(), any(), anyLong());
        // Un refus est gardé lui aussi.
        tasks(task(2, harness("b")));
        when(client.probe(any(), any(), any(), any(), anyLong()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("b", false, BROKEN)));
        for (int i = 0; i < 2; i++) {
            assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER)).isInstanceOf(InvalidQuizException.class);
        }
        verify(client, times(4)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Sonde longue : 503 « en cours », elle continue ; une à la fois par enseignant ; le nouvel essai reprend")
    void sondeLongue_continueEtReprend() throws Exception {
        tasks(task(1, harness("a")), task(2, harness("b")));
        CountDownLatch release = new CountDownLatch(1);
        AtomicInteger calls = new AtomicInteger();
        when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            if (calls.incrementAndGet() == 1) release.await(10, TimeUnit.SECONDS);
            return List.of();
        });
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.RUNNING));
        // Même enseignant, autre contenu, pendant ce temps : il attend la sonde en cours, n'en
        // lance pas d'autre.
        QuizDetailDTO other = QuizDetailDTO.builder().isPublished(true).title("autre").build();
        when(quizService.harnessProbeTasks(8, other)).thenReturn(List.of(
                new QuizService.HarnessProbeTask(1, "C", "int g;", 2000, List.of(harness("z")))));
        assertThatThrownBy(() -> guard.requirePublishable(8, other, USER))
                .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.RUNNING));
        assertThat(calls.get()).isEqualTo(1);
        // Un autre enseignant n'est pas bloqué.
        assertThatCode(() -> guard.requirePublishable(8, other, "autre@test.ca")).doesNotThrowAnyException();
        release.countDown();
        // Le nouvel essai reprend : la tâche de fond a fini les deux questions.
        long until = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (true) {
            try {
                guard.requirePublishable(7, dto, USER);
                break;
            } catch (HarnessCheckUnavailableException e) {
                assertThat(System.nanoTime()).isLessThan(until);
            }
        }
        assertThat(calls.get()).isEqualTo(3);
    }

    @Test
    @DisplayName("Une requête en attente par enseignant : la suivante, concurrente, a 503 BUSY sans attendre")
    void uneAttenteParEnseignant() throws Exception {
        QuizHarnessGuard patient = new QuizHarnessGuard(quizService, client, executor, 10_000, now::get);
        try {
            tasks(task(1, harness("a")));
            CountDownLatch inProbe = new CountDownLatch(1);
            CountDownLatch release = new CountDownLatch(1);
            when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
                inProbe.countDown();
                release.await(10, TimeUnit.SECONDS);
                return List.of();
            });
            java.util.concurrent.atomic.AtomicReference<Throwable> first = new java.util.concurrent.atomic.AtomicReference<>();
            Thread t = Thread.ofVirtual().start(() -> {
                try {
                    patient.requirePublishable(7, dto, USER);
                } catch (Throwable e) {
                    first.set(e);
                }
            });
            assertThat(inProbe.await(5, TimeUnit.SECONDS)).isTrue();
            long start = System.nanoTime();
            assertThatThrownBy(() -> patient.requirePublishable(7, dto, USER))
                    .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.BUSY));
            assertThat(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - start)).isLessThan(2_000);
            release.countDown();
            t.join(5_000);
            assertThat(first.get()).isNull();
            // Place rendue : le même enseignant peut de nouveau attendre (ici, tout est connu).
            assertThatCode(() -> patient.requirePublishable(7, dto, USER)).doesNotThrowAnyException();
            // Place rendue aussi après un refus de la limite et après un échec.
            tasks(task(2, harness("b")));
            when(client.probe(any(), any(), any(), any(), anyLong())).thenThrow(new CodeVerificationUnavailableException())
                    .thenReturn(List.of());
            assertThatThrownBy(() -> patient.requirePublishable(7, dto, USER)).isInstanceOf(HarnessCheckUnavailableException.class);
            assertThatCode(() -> patient.requirePublishable(7, dto, USER)).doesNotThrowAnyException();
        } finally {
            patient.shutdown();
        }
    }

    @Test
    @DisplayName("Tâches lues HORS du fil de la requête (sa session JPA tiendrait une connexion pendant l'attente) ; refus de validation tels quels")
    void tachesLuesHorsDuFilDeLaRequete() {
        Thread caller = Thread.currentThread();
        AtomicReference<Thread> reader = new AtomicReference<>();
        when(quizService.harnessProbeTasks(7, dto)).thenAnswer(inv -> {
            reader.set(Thread.currentThread());
            return List.of();
        });
        guard.requirePublishable(7, dto, USER);
        assertThat(reader.get()).isNotNull().isNotSameAs(caller);
        org.mockito.Mockito.doThrow(new InvalidQuizException("Question 1 : trop long")).when(quizService).harnessProbeTasks(7, dto);
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(InvalidQuizException.class).hasMessage("Question 1 : trop long");
        org.mockito.Mockito.doThrow(new StackOverflowError()).when(quizService).harnessProbeTasks(7, dto);
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER)).isInstanceOf(StackOverflowError.class);
    }

    @Test
    @DisplayName("Exécuteur arrêté (fermeture) : la lecture des tâches est refusée → 503 « impossible »")
    void executeurArrete() {
        tasks(task(1, harness("a")));
        guard.shutdown();
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
        verify(client, never()).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Refus à la 1re question : la tâche s'arrête, la 2e n'est pas sondée")
    void refusArreteLaTache() {
        tasks(task(1, harness("a")), task(2, harness("b")));
        when(client.probe(any(), any(), any(), any(), anyLong()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("a", false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(InvalidQuizException.class).hasMessageStartingWith("Question 1, cas « a »");
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Panne inattendue de la sonde (Error comprise) → 503 « impossible », jamais un succès")
    void panneInattendue() {
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenThrow(new IllegalStateException("x"))
                .thenThrow(new StackOverflowError());
        for (int i = 0; i < 2; i++) {
            assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                    .isInstanceOfSatisfying(HarnessCheckUnavailableException.class, e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
        }
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Durée de vie prolongée à chaque lecture")
    void dureeDeVieGlissante() {
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
        guard.requirePublishable(7, dto, USER);
        for (int i = 0; i < 3; i++) {
            now.addAndGet(QuizHarnessGuard.RESULT_TTL_MS - 1);
            guard.requirePublishable(7, dto, USER);
        }
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
    }

    private List<QuizService.HarnessProbeTask> distinctTasks(String prefix, int count) {
        List<QuizService.HarnessProbeTask> list = new java.util.ArrayList<>();
        for (int i = 0; i < count; i++) {
            list.add(new QuizService.HarnessProbeTask(1, "C", "int " + prefix + i + ";", 2000, List.of(harness("a"))));
        }
        return list;
    }

    private void publish(List<QuizService.HarnessProbeTask> list) {
        publish(guard, list);
    }

    private void publish(QuizHarnessGuard target, List<QuizService.HarnessProbeTask> list) {
        when(quizService.harnessProbeTasks(7, dto)).thenReturn(list);
        target.requirePublishable(7, dto, USER);
    }

    /**
     * Garde à attente LARGE pour les tests de bornes : ~1 000 sondes d'un coup dépassaient
     * parfois les 300 ms du garde partagé sur une machine chargée (503 RUNNING), alors que
     * ces tests ne vérifient pas le délai.
     */
    private QuizHarnessGuard patientGuard() {
        return new QuizHarnessGuard(quizService, client, executor, 10_000, now::get);
    }

    @Test
    @DisplayName("Résultats bornés, plein sans expiré : tout vidé")
    void resultatsBornes_videSiRienNExpire() {
        QuizHarnessGuard patient = patientGuard();
        try {
            when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
            List<QuizService.HarnessProbeTask> fill = distinctTasks("x", QuizHarnessGuard.MAX_RESULTS);
            publish(patient, fill);
            publish(patient, distinctTasks("neuf", 1));
            publish(patient, List.of(fill.get(0))); // vidé : resondé
            verify(client, times(QuizHarnessGuard.MAX_RESULTS + 2)).probe(any(), any(), any(), any(), anyLong());
        } finally {
            patient.shutdown();
        }
    }

    @Test
    @DisplayName("Résultats bornés : les expirés retirés d'abord, un récent reste gardé")
    void resultatsBornes_expiresDAbord() {
        QuizHarnessGuard patient = patientGuard();
        try {
            when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
            publish(patient, distinctTasks("x", QuizHarnessGuard.MAX_RESULTS - 1));
            now.addAndGet(QuizHarnessGuard.RESULT_TTL_MS / 2);
            List<QuizService.HarnessProbeTask> kept = distinctTasks("garde", 1);
            publish(patient, kept);
            now.addAndGet(QuizHarnessGuard.RESULT_TTL_MS / 2); // les premiers expirent, pas `kept`
            publish(patient, distinctTasks("neuf", 1));
            publish(patient, kept); // toujours gardé
            verify(client, times(QuizHarnessGuard.MAX_RESULTS + 1)).probe(any(), any(), any(), any(), anyLong());
        } finally {
            patient.shutdown();
        }
    }

    /** Lance {@code requirePublishable} sur un fil à part ; rend ce fil, l'issue dans {@code thrown}
     *  et l'état du drapeau d'interruption à la sortie dans {@code interruptedAfter}. */
    private Thread publishInThread(QuizHarnessGuard target, AtomicReference<Throwable> thrown,
            AtomicReference<Boolean> interruptedAfter) {
        return Thread.ofPlatform().start(() -> {
            try {
                target.requirePublishable(7, dto, USER);
            } catch (Throwable e) {
                thrown.set(e);
            }
            interruptedAfter.set(Thread.currentThread().isInterrupted());
        });
    }

    @Test
    @DisplayName("Requête interrompue PENDANT l'attente de la sonde → 503 « impossible », drapeau rétabli")
    void attenteInterrompue() throws Exception {
        QuizHarnessGuard patient = new QuizHarnessGuard(quizService, client, executor, 10_000, now::get);
        tasks(task(1, harness("a")));
        CountDownLatch inProbe = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            inProbe.countDown();
            release.await(10, TimeUnit.SECONDS);
            return List.of();
        });
        AtomicReference<Throwable> thrown = new AtomicReference<>();
        AtomicReference<Boolean> interruptedAfter = new AtomicReference<>();
        Thread caller = publishInThread(patient, thrown, interruptedAfter);
        try {
            assertThat(inProbe.await(5, TimeUnit.SECONDS)).isTrue(); // la requête attend la sonde
            caller.interrupt();
            caller.join(5_000);
            assertThat(thrown.get()).isInstanceOfSatisfying(HarnessCheckUnavailableException.class,
                    e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
            assertThat(interruptedAfter.get()).isTrue();
        } finally {
            release.countDown();
            patient.shutdown();
        }
    }

    @Test
    @DisplayName("Requête interrompue PENDANT la lecture des tâches → 503 « impossible », drapeau rétabli")
    void lectureInterrompue() throws Exception {
        CountDownLatch inRead = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(quizService.harnessProbeTasks(7, dto)).thenAnswer(inv -> {
            inRead.countDown();
            release.await(10, TimeUnit.SECONDS);
            return List.of();
        });
        AtomicReference<Throwable> thrown = new AtomicReference<>();
        AtomicReference<Boolean> interruptedAfter = new AtomicReference<>();
        Thread caller = publishInThread(guard, thrown, interruptedAfter);
        try {
            assertThat(inRead.await(5, TimeUnit.SECONDS)).isTrue();
            caller.interrupt();
            caller.join(5_000);
            assertThat(thrown.get()).isInstanceOfSatisfying(HarnessCheckUnavailableException.class,
                    e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
            assertThat(interruptedAfter.get()).isTrue();
        } finally {
            release.countDown();
        }
    }

    @Test
    @DisplayName("Sonde refusée par l'exécuteur (lecture acceptée) → 503 « impossible », sonde retirée : le nouvel essai en relance une")
    void sondeRefuseeParLExecuteur() {
        java.util.concurrent.atomic.AtomicInteger executions = new java.util.concurrent.atomic.AtomicInteger();
        ExecutorService rejectsSecond = new java.util.concurrent.AbstractExecutorService() {
            @Override public void execute(Runnable command) {
                if (executions.incrementAndGet() == 2) {
                    throw new java.util.concurrent.RejectedExecutionException("plein");
                }
                executor.execute(command);
            }
            @Override public void shutdown() { executor.shutdown(); }
            @Override public List<Runnable> shutdownNow() { return executor.shutdownNow(); }
            @Override public boolean isShutdown() { return executor.isShutdown(); }
            @Override public boolean isTerminated() { return executor.isTerminated(); }
            @Override public boolean awaitTermination(long t, TimeUnit u) throws InterruptedException {
                return executor.awaitTermination(t, u);
            }
        };
        QuizHarnessGuard fragile = new QuizHarnessGuard(quizService, client, rejectsSecond, 2_000, now::get);
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
        // 1 : lecture acceptée ; 2 : sonde refusée.
        assertThatThrownBy(() -> fragile.requirePublishable(7, dto, USER))
                .isInstanceOfSatisfying(HarnessCheckUnavailableException.class,
                        e -> assertThat(e.state()).isEqualTo(HarnessCheckUnavailableException.State.UNAVAILABLE));
        verify(client, never()).probe(any(), any(), any(), any(), anyLong());
        // Nouvel essai : la sonde refusée ne bloque pas la place, une nouvelle part.
        assertThatCode(() -> fragile.requirePublishable(7, dto, USER)).doesNotThrowAnyException();
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Sans en-tête d'utilisateur (appel direct) : une clé commune, vérification faite")
    void sansUtilisateur() {
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenReturn(List.of());
        assertThatCode(() -> guard.requirePublishable(7, dto, null)).doesNotThrowAnyException();
    }

    @Test
    @DisplayName("Empreinte : les champs ne se confondent pas")
    void empreinteDistincte() {
        var h = List.of(harness("a"));
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "ab", 1, h)))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "Ca", "b", 1, h)));
        // Frontière entre deux champs (préfixe de longueur) : harnais nommé "a:" de code "b" et
        // harnais nommé "a" de code ":b" ne se confondent pas.
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1,
                List.of(new ExecutionClient.Harness("a:", "b", 1)))))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1,
                        List.of(new ExecutionClient.Harness("a", ":b", 1)))));
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, h)))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 2, h)));
        // Langage seul différent (même code, mêmes harnais) : C et C++ ne partagent pas un verdict.
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, h)))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C++", "x", 1, h)));
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, h)))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1,
                        List.of(new ExecutionClient.Harness("a", "return f(2) == 2;", 1)))));
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, h)))
                .isNotEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, List.of(harness("b")))));
        assertThat(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(1, "C", "x", 1, h)))
                .isEqualTo(QuizHarnessGuard.key(new QuizService.HarnessProbeTask(9, "C", "x", 1, h)));
    }

    @Test
    @DisplayName("Diagnostic borné")
    void diagnosticBorne() {
        String message = QuizHarnessGuard.refusal(1, "a", "x".repeat(5000)).getMessage();
        assertThat(message).endsWith("x…").hasSizeLessThan(QuizHarnessGuard.MAX_DIAGNOSTIC + 300);
    }
}
