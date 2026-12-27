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

    @org.springframework.beans.factory.annotation.Autowired
    public QuizHarnessGuard(QuizService quizService, ExecutionClient executionClient) {
        this(quizService, executionClient, System::currentTimeMillis);
    }

    QuizHarnessGuard(QuizService quizService, ExecutionClient executionClient,
            java.util.function.LongSupplier clock) {
        this.quizService = quizService;
        this.executionClient = executionClient;
        this.clock = clock;
    }

    /** Enseignants dont une sonde est en cours : une à la fois (les sondes prennent des places
     *  du sandbox partagées avec la correction des étudiants, sans limite par utilisateur sur
     *  le chemin interne). */
    private final java.util.Set<String> inFlight = java.util.concurrent.ConcurrentHashMap.newKeySet();
    /** Fin estimée (horloge {@link #clock}, ms) d'une sonde abandonnée par core sur délai, qui
     *  tourne encore dans execution-service : l'enseignant n'en relance pas d'autre d'ici là. */
    private final java.util.Map<String, Long> busyUntil = new java.util.concurrent.ConcurrentHashMap<>();
    private final java.util.function.LongSupplier clock;

    /**
     * Lève {@link InvalidQuizException} (400) ou {@link HarnessCheckUnavailableException} (503).
     * {@code user} : courriel de l'enseignant (en-tête du gateway), clé de la limite. Toutes les
     * questions sondées tiennent dans UNE échéance, {@link ExecutionClient#PROBE_MAX_READ_MS} :
     * la requête d'enregistrement répond avant le délai du proxy (300 s), rien n'est écrit sinon.
     */
    public void requirePublishable(Integer quizId, QuizDetailDTO dto, String user) {
        List<QuizService.HarnessProbeTask> tasks = quizService.harnessProbeTasks(quizId, dto);
        if (tasks.isEmpty()) return;
        String key = user == null ? "" : user;
        Long busy = busyUntil.get(key);
        if (busy != null && clock.getAsLong() < busy) throw new HarnessCheckUnavailableException();
        busyUntil.remove(key);
        if (!inFlight.add(key)) throw new HarnessCheckUnavailableException();
        try {
            long deadline = clock.getAsLong() + ExecutionClient.PROBE_MAX_READ_MS;
            for (QuizService.HarnessProbeTask task : tasks) check(task, key, deadline);
        } finally {
            inFlight.remove(key);
        }
    }

    private void check(QuizService.HarnessProbeTask task, String key, long deadline) {
        long start = clock.getAsLong();
        long remaining = deadline - start;
        if (remaining <= 0) throw new HarnessCheckUnavailableException();
        List<ExecutionClient.CaseVerdict> verdicts;
        try {
            verdicts = executionClient.probe(task.language(), task.startCode(), task.harnesses(),
                    task.timeoutMs(), remaining);
        } catch (CodeVerificationUnavailableException e) {
            if (clock.getAsLong() - start >= remaining - 1_000) {
                // Abandon sur délai : la sonde tourne encore côté serveur.
                busyUntil.put(key, start + executionClient.probeServerBudgetMs(task.language(),
                        task.harnesses().size(), task.timeoutMs()));
            }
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
