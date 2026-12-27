package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.argThat;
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
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

/** Publication refusée sur un harnais prouvé cassé (#116), jamais sur une sonde sans preuve. */
class QuizHarnessGuardTest {

    private static final String BROKEN = "Le harnais ne compile pas contre le code soumis :\n"
            + "noteur.c:3:1: error: expected ';'";
    private static final String START = "int f(int x) { return x; }";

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
        guard.requirePublishable(7, dto);
        verify(client, never()).probe(any(), any(), any(), any());
    }

    @Test
    @DisplayName("Harnais qui tournent (même faux contre le code de départ) → publication acceptée")
    void harnaisQuiTournent_accepte() {
        tasks(task(1, harness("a"), harness("b")));
        when(client.probe(eq("C"), eq(START), any(), eq(2000))).thenReturn(List.of(
                new ExecutionClient.CaseVerdict("a", true, null),
                new ExecutionClient.CaseVerdict("b", false, "Le harnais a renvoyé faux")));
        assertThatCode(() -> guard.requirePublishable(7, dto)).doesNotThrowAnyException();
    }

    @Test
    @DisplayName("Diagnostic du compilateur → 400 qui nomme la question et le cas, diagnostic compris")
    void harnaisCasse_refuse() {
        tasks(task(3, harness("a")));
        when(client.probe(any(), any(), any(), any()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("a", false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto))
                .isInstanceOf(InvalidQuizException.class)
                .hasMessageStartingWith("Question 3, cas « a » : ")
                .hasMessageContaining("expected ';'");
    }

    @Test
    @DisplayName("502 « a_revoir » d'un cas sans preuve → les AUTRES cas sont rejoués, sans lui")
    void aRevoirSansPreuve_rejoueLesAutres() {
        tasks(task(2, harness(null), harness("b")));
        when(client.probe(any(), any(), argThat(l -> l != null && l.size() == 2), any()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("cas 1", false, "API absente")));
        when(client.probe(any(), any(), argThat(l -> l != null && l.size() == 1), any()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("b", false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto))
                .isInstanceOf(InvalidQuizException.class)
                .hasMessageStartingWith("Question 2, cas « b » : ");
        verify(client).probe(any(), any(), argThat(l -> l != null && l.size() == 1
                && "b".equals(l.get(0).name())), any());
    }

    @Test
    @DisplayName("Cas en cause non rattachable (nom inconnu ou en double) → arrêt sans refus ni boucle")
    void casNonRattachable_arret() {
        tasks(task(1, harness("x"), harness("x")));
        when(client.probe(any(), any(), any(), any()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict("x", false, "API absente")));
        assertThatCode(() -> guard.requirePublishable(7, dto)).doesNotThrowAnyException();
        when(client.probe(any(), any(), any(), any()))
                .thenReturn(List.of(new ExecutionClient.CaseVerdict(null, false, BROKEN)));
        assertThatThrownBy(() -> guard.requirePublishable(7, dto))
                .isInstanceOf(InvalidQuizException.class).hasMessageStartingWith("Question 1 : ");
        verify(client, times(2)).probe(any(), any(), any(), any());
    }

    @Test
    @DisplayName("Service d'exécution indisponible → 503, aucune autre question sondée")
    void indisponible_503() {
        tasks(task(1, harness("a")), task(2, harness("b")));
        when(client.probe(any(), any(), any(), any())).thenThrow(new CodeVerificationUnavailableException());
        assertThatThrownBy(() -> guard.requirePublishable(7, dto)).isInstanceOf(HarnessCheckUnavailableException.class);
        verify(client, times(1)).probe(any(), any(), any(), any());
    }

    @Test
    @DisplayName("Diagnostic borné")
    void diagnosticBorne() {
        String message = QuizHarnessGuard.refusal(1, "a", "x".repeat(5000)).getMessage();
        org.assertj.core.api.Assertions.assertThat(message).endsWith("x…")
                .hasSizeLessThan(QuizHarnessGuard.MAX_DIAGNOSTIC + 300);
    }
}
