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
import java.util.concurrent.atomic.AtomicReference;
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
    private final QuizHarnessGuard guard = new QuizHarnessGuard(quizService, client);
    private final QuizDetailDTO dto = QuizDetailDTO.builder().isPublished(true).build();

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
    @DisplayName("Service d'exécution indisponible → 503, aucune autre question sondée, verrou rendu")
    void indisponible_503() {
        tasks(task(1, harness("a")), task(2, harness("b")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenThrow(new CodeVerificationUnavailableException());
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
        // Verrou rendu : le nouvel essai sonde de nouveau.
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Une sonde à la fois par enseignant : la seconde, concurrente, est refusée (503)")
    void uneSondeALaFoisParEnseignant() throws Exception {
        tasks(task(1, harness("a")));
        CountDownLatch inProbe = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            inProbe.countDown();
            release.await(5, TimeUnit.SECONDS);
            return List.of();
        });
        AtomicReference<Throwable> first = new AtomicReference<>();
        Thread t = new Thread(() -> {
            try {
                guard.requirePublishable(7, dto, USER);
            } catch (Throwable e) {
                first.set(e);
            }
        });
        t.start();
        assertThat(inProbe.await(5, TimeUnit.SECONDS)).isTrue();
        assertThatThrownBy(() -> guard.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        // Un autre enseignant n'est pas bloqué.
        assertThatCode(() -> {
            release.countDown();
            guard.requirePublishable(7, dto, "autre@test.ca");
        }).doesNotThrowAnyException();
        t.join(5000);
        assertThat(first.get()).isNull();
    }

    @Test
    @DisplayName("UNE échéance pour toute la requête : budget restant décroissant, puis 503 sans sonder la suite")
    void echeanceCommune() {
        java.util.concurrent.atomic.AtomicLong now = new java.util.concurrent.atomic.AtomicLong(1_000_000);
        QuizHarnessGuard timed = new QuizHarnessGuard(quizService, client, now::get);
        tasks(task(1, harness("a")), task(2, harness("b")), task(3, harness("c")));
        java.util.List<Long> budgets = new java.util.ArrayList<>();
        when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            budgets.add(inv.getArgument(4));
            now.addAndGet(150_000); // chaque sonde prend 150 s
            return List.of();
        });
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        assertThat(budgets).containsExactly(ExecutionClient.PROBE_MAX_READ_MS,
                ExecutionClient.PROBE_MAX_READ_MS - 150_000);
    }

    @Test
    @DisplayName("Sonde abandonnée sur délai : l'enseignant n'en relance pas tant qu'elle tourne côté serveur")
    void abandonSurDelai_occupeJusquaLaFinServeur() {
        java.util.concurrent.atomic.AtomicLong now = new java.util.concurrent.atomic.AtomicLong(0);
        QuizHarnessGuard timed = new QuizHarnessGuard(quizService, client, now::get);
        tasks(task(1, harness("a")));
        when(client.probeServerBudgetMs(any(), org.mockito.ArgumentMatchers.anyInt(), any())).thenReturn(600_000L);
        when(client.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            now.addAndGet(ExecutionClient.PROBE_MAX_READ_MS);
            throw new CodeVerificationUnavailableException();
        });
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        now.set(500_000);
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, USER))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(1)).probe(any(), any(), any(), any(), anyLong());
        // Autre enseignant : libre ; après la fin estimée : de nouveau permis.
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, "autre@test.ca"))
                .isInstanceOf(HarnessCheckUnavailableException.class);
        now.set(600_001);
        org.mockito.Mockito.doReturn(List.of()).when(client).probe(any(), any(), any(), any(), anyLong());
        assertThatCode(() -> timed.requirePublishable(7, dto, USER)).doesNotThrowAnyException();
    }

    @Test
    @DisplayName("Refus rapide (429, injoignable) : pas d'occupation, le nouvel essai sonde")
    void refusRapide_pasDOccupation() {
        java.util.concurrent.atomic.AtomicLong now = new java.util.concurrent.atomic.AtomicLong(0);
        QuizHarnessGuard timed = new QuizHarnessGuard(quizService, client, now::get);
        tasks(task(1, harness("a")));
        when(client.probe(any(), any(), any(), any(), anyLong())).thenThrow(new CodeVerificationUnavailableException());
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, USER)).isInstanceOf(HarnessCheckUnavailableException.class);
        assertThatThrownBy(() -> timed.requirePublishable(7, dto, USER)).isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(2)).probe(any(), any(), any(), any(), anyLong());
    }

    @Test
    @DisplayName("Diagnostic borné")
    void diagnosticBorne() {
        String message = QuizHarnessGuard.refusal(1, "a", "x".repeat(5000)).getMessage();
        assertThat(message).endsWith("x…").hasSizeLessThan(QuizHarnessGuard.MAX_DIAGNOSTIC + 300);
    }
}
