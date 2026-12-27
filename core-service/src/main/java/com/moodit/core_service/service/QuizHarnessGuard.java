package com.moodit.core_service.service;

import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.exception.CodeVerificationUnavailableException;
import com.moodit.core_service.exception.HarnessCheckUnavailableException;
import com.moodit.core_service.exception.InvalidQuizException;
import org.springframework.stereotype.Service;

import java.util.ArrayList;
import java.util.List;

/**
 * Pas de quiz PUBLIÉ dont un harnais est cassé (#116). Un harnais qui ne compile pas contre
 * l'API du code de départ ne peut noter personne : en relecture, chaque tentative allait à
 * l'enseignant ; en formatif, chaque étudiant avait 0. À l'enregistrement d'un quiz publié,
 * chaque question Code nouvelle ou modifiée joue son code de départ contre ses harnais (le
 * chemin de la correction) ; une PREUVE de harnais cassé (cf. {@link HarnessProbeClassifier})
 * refuse l'enregistrement avec le diagnostic du compilateur. Appelé par les contrôleurs AVANT
 * la transaction d'écriture : la sonde peut durer, et rien n'est écrit si elle refuse.
 */
@Service
public class QuizHarnessGuard {

    /** Diagnostic montré à l'enseignant : borné, comme celui du superviseur. */
    static final int MAX_DIAGNOSTIC = 1500;

    private final QuizService quizService;
    private final ExecutionClient executionClient;

    public QuizHarnessGuard(QuizService quizService, ExecutionClient executionClient) {
        this.quizService = quizService;
        this.executionClient = executionClient;
    }

    /** Lève {@link InvalidQuizException} (400) ou {@link HarnessCheckUnavailableException} (503). */
    public void requirePublishable(Integer quizId, QuizDetailDTO dto) {
        for (QuizService.HarnessProbeTask task : quizService.harnessProbeTasks(quizId, dto)) {
            check(task);
        }
    }

    private void check(QuizService.HarnessProbeTask task) {
        // Noms EFFECTIFS fixés une fois (« cas N » d'après la position d'origine) : un 502
        // « a_revoir » ne rend que le premier cas en cause, et les suivants sont rejoués sans lui.
        List<ExecutionClient.Harness> remaining = new ArrayList<>();
        for (int i = 0; i < task.harnesses().size(); i++) {
            ExecutionClient.Harness h = task.harnesses().get(i);
            String name = h.name() == null || h.name().isBlank() ? "cas " + (i + 1) : h.name();
            remaining.add(new ExecutionClient.Harness(name, h.harnessCode(), h.weight()));
        }
        while (!remaining.isEmpty()) {
            List<ExecutionClient.CaseVerdict> verdicts;
            try {
                verdicts = executionClient.probe(task.language(), task.startCode(), List.copyOf(remaining),
                        task.timeoutMs());
            } catch (CodeVerificationUnavailableException e) {
                throw new HarnessCheckUnavailableException();
            }
            boolean allCases = verdicts.size() == remaining.size();
            for (ExecutionClient.CaseVerdict v : verdicts) {
                String diagnostic = HarnessProbeClassifier.blockingDiagnostic(task.language(), task.startCode(),
                        v.passed(), v.detail());
                if (diagnostic != null) throw refusal(task.position(), v.name(), diagnostic);
            }
            if (allCases) return;
            // 502 « a_revoir » d'un seul cas, non bloquant : les autres n'ont pas été vus.
            String seen = verdicts.get(0).name();
            if (seen == null || remaining.stream().filter(h -> h.name().equals(seen)).count() != 1) {
                return; // cas non rattachable (nom ambigu) : rien de plus à prouver ici
            }
            remaining.removeIf(h -> h.name().equals(seen));
        }
    }

    static InvalidQuizException refusal(int position, String caseName, String diagnostic) {
        String where = caseName == null ? "Question " + position : "Question " + position + ", cas « " + caseName + " »";
        String text = diagnostic.length() <= MAX_DIAGNOSTIC ? diagnostic : diagnostic.substring(0, MAX_DIAGNOSTIC) + "…";
        return new InvalidQuizException(where + " : ce harnais ne peut noter personne contre le code de "
                + "départ. Corrigez-le avant de publier le quiz (ou enregistrez-le sans le publier).\n\n" + text);
    }
}
