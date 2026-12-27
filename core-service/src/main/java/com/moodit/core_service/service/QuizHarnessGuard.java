package com.moodit.core_service.service;

import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.exception.CodeVerificationUnavailableException;
import com.moodit.core_service.exception.HarnessCheckUnavailableException;
import com.moodit.core_service.exception.InvalidQuizException;
import org.springframework.stereotype.Service;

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

    /** Enseignants dont une sonde est en cours : une à la fois (les sondes prennent des places
     *  du sandbox partagées avec la correction des étudiants, sans limite par utilisateur sur
     *  le chemin interne). */
    private final java.util.Set<String> inFlight = java.util.concurrent.ConcurrentHashMap.newKeySet();

    /**
     * Lève {@link InvalidQuizException} (400) ou {@link HarnessCheckUnavailableException} (503).
     * {@code user} : courriel de l'enseignant (en-tête du gateway), clé de la limite.
     */
    public void requirePublishable(Integer quizId, QuizDetailDTO dto, String user) {
        List<QuizService.HarnessProbeTask> tasks = quizService.harnessProbeTasks(quizId, dto);
        if (tasks.isEmpty()) return;
        String key = user == null ? "" : user;
        if (!inFlight.add(key)) throw new HarnessCheckUnavailableException();
        try {
            for (QuizService.HarnessProbeTask task : tasks) check(task);
        } finally {
            inFlight.remove(key);
        }
    }

    private void check(QuizService.HarnessProbeTask task) {
        List<ExecutionClient.CaseVerdict> verdicts;
        try {
            verdicts = executionClient.probe(task.language(), task.startCode(), task.harnesses(), task.timeoutMs());
        } catch (CodeVerificationUnavailableException e) {
            throw new HarnessCheckUnavailableException();
        }
        for (ExecutionClient.CaseVerdict v : verdicts) {
            String diagnostic = HarnessProbeClassifier.blockingDiagnostic(task.language(), task.startCode(),
                    v.passed(), v.detail());
            if (diagnostic != null) throw refusal(task.position(), v.name(), diagnostic);
        }
    }

    static InvalidQuizException refusal(int position, String caseName, String diagnostic) {
        String where = caseName == null ? "Question " + position : "Question " + position + ", cas « " + caseName + " »";
        String text = diagnostic.length() <= MAX_DIAGNOSTIC ? diagnostic : diagnostic.substring(0, MAX_DIAGNOSTIC) + "…";
        return new InvalidQuizException(where + " : ce harnais ne peut noter personne contre le code de "
                + "départ. Corrigez-le avant de publier le quiz (ou enregistrez-le sans le publier).\n\n" + text);
    }
}
