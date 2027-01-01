package com.moodit.core_service.service;

import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.exception.CodeVerificationUnavailableException;
import com.moodit.core_service.exception.HarnessCheckUnavailableException;
import com.moodit.core_service.exception.InvalidQuizException;
import jakarta.annotation.PreDestroy;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.LongSupplier;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

/**
 * Pas de quiz PUBLIÉ dont un harnais est cassé (#116). Un harnais qui ne compile pas contre
 * l'API du code de départ ne peut noter personne : en relecture, chaque tentative allait à
 * l'enseignant ; en formatif, chaque étudiant avait 0. À l'enregistrement d'un quiz publié,
 * chaque question Code nouvelle ou modifiée joue son code de départ contre ses harnais (le
 * chemin de la correction) ; une PREUVE de harnais cassé (cf. {@link HarnessProbeClassifier})
 * refuse l'enregistrement avec le diagnostic du compilateur. Appelé par les contrôleurs AVANT
 * la transaction d'écriture : la sonde peut durer, et rien n'est écrit si elle refuse.
 *
 * <p>Les sondes tournent dans une tâche de fond, UNE à la fois par enseignant (elles prennent
 * des places du sandbox partagées avec la correction des étudiants). La requête attend au plus
 * {@link #PUBLISH_WAIT_MS} — elle répond avant le délai du proxy (300 s) — puis
 * rend 503 « en cours » ; la tâche continue, et ses résultats sont gardés
 * ({@link #RESULT_TTL_MS}, par contenu de question) : le nouvel essai reprend où elle en est,
 * au lieu de tout resonder, ou d'attendre une fin estimée au pire.
 */
@Service
public class QuizHarnessGuard {

    private static final Logger log = LoggerFactory.getLogger(QuizHarnessGuard.class);

    /**
     * Attente maximale de la requête d'enregistrement : le proxy du frontend la coupe à 300 s
     * (frontend/Dockerfile, location /api/). Core répond AVANT lui — 503 « en cours », rien
     * d'écrit, la sonde continue en tâche de fond —, au lieu d'un 504 suivi d'une écriture
     * tardive (et d'un quiz en double au nouvel essai d'une création).
     */
    static final long PUBLISH_WAIT_MS = 240_000;

    /** Requêtes en attente d'une sonde, par enseignant ; au-delà : 503 BUSY immédiat. */
    static final int MAX_WAITERS = 1;

    /** Diagnostic montré à l'enseignant : borné, comme celui du superviseur. */
    static final int MAX_DIAGNOSTIC = 1500;
    /** Durée de vie d'un résultat de sonde depuis sa dernière lecture (le même contenu n'est pas
     *  resondé d'ici là). */
    static final long RESULT_TTL_MS = 30 * 60_000L;
    /** Résultats gardés au plus (au-delà : les expirés retirés, puis tout, faute de mieux). */
    static final int MAX_RESULTS = 1024;

    /** Résultat d'une question sondée : {@code diagnostic} null = aucune preuve de harnais cassé. */
    private record Result(String caseName, String diagnostic, long expiresAt) {}

    /** Sonde de fond d'un enseignant : ses questions, dans l'ordre. */
    private static final class Job {
        final List<QuizService.HarnessProbeTask> tasks;
        final CompletableFuture<Void> done = new CompletableFuture<>();

        Job(List<QuizService.HarnessProbeTask> tasks) {
            this.tasks = tasks;
        }
    }

    private final QuizService quizService;
    private final ExecutionClient executionClient;
    private final ExecutorService executor;
    private final long waitMs;
    private final LongSupplier clock;
    private final Map<String, Job> jobs = new ConcurrentHashMap<>();
    /** Requêtes d'un enseignant qui attendent une sonde : une à la fois (MAX_WAITERS). Sans
     *  borne, des enregistrements concurrents du même compte, chacun bloqué jusqu'à
     *  PUBLISH_WAIT_MS sur un fil de requête, épuisaient les fils de core pour tout le monde. */
    private final Map<String, Integer> waiting = new ConcurrentHashMap<>();
    private final Map<String, Result> results = new ConcurrentHashMap<>();

    @Autowired
    public QuizHarnessGuard(QuizService quizService, ExecutionClient executionClient) {
        this(quizService, executionClient, Executors.newVirtualThreadPerTaskExecutor(),
                PUBLISH_WAIT_MS, System::currentTimeMillis);
    }

    QuizHarnessGuard(QuizService quizService, ExecutionClient executionClient, ExecutorService executor,
            long waitMs, LongSupplier clock) {
        this.quizService = quizService;
        this.executionClient = executionClient;
        this.executor = executor;
        this.waitMs = waitMs;
        this.clock = clock;
    }

    @PreDestroy
    void shutdown() {
        executor.shutdownNow();
    }

    /**
     * Lève {@link InvalidQuizException} (400) ou {@link HarnessCheckUnavailableException} (503).
     * {@code user} : courriel de l'enseignant (en-tête du gateway), clé de la limite.
     */
    public void requirePublishable(Integer quizId, QuizDetailDTO dto, String user) {
        List<QuizService.HarnessProbeTask> tasks = outsideRequestSession(
                () -> quizService.harnessProbeTasks(quizId, dto));
        if (tasks.isEmpty()) return;
        String owner = user == null ? "" : user;
        long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(waitMs);
        boolean registered = false;
        try {
            while (true) {
                List<QuizService.HarnessProbeTask> missing = new ArrayList<>();
                for (QuizService.HarnessProbeTask task : tasks) {
                    Result r = known(task);
                    if (r == null) missing.add(task);
                    else if (r.diagnostic() != null) throw refusal(task.position(), r.caseName(), r.diagnostic());
                }
                if (missing.isEmpty()) return;
                // Il faut attendre : une requête à la fois par enseignant (les autres : 503 BUSY
                // tout de suite), sans quoi elles tenaient chacune un fil de requête.
                if (!registered) {
                    registered = true;
                    if (waiting.merge(owner, 1, Integer::sum) > MAX_WAITERS) {
                        // Rien n'est lancé pour CETTE requête : ni « en cours » ni « impossible ».
                        throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.BUSY);
                    }
                }
                // Une sonde de fond par enseignant : la sienne, ou celle déjà en cours (d'une autre
                // version du quiz, d'un autre onglet) — attendue, puis on recommence.
                Job created = new Job(missing);
                Job job = jobs.putIfAbsent(owner, created);
                if (job == null) {
                    job = created;
                    start(owner, created);
                }
                try {
                    job.done.get(deadline - System.nanoTime(), TimeUnit.NANOSECONDS);
                } catch (TimeoutException e) {
                    throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.RUNNING);
                } catch (ExecutionException e) {
                    throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.UNAVAILABLE);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.UNAVAILABLE);
                }
            }
        } finally {
            if (registered) waiting.computeIfPresent(owner, (k, n) -> n <= 1 ? null : n - 1);
        }
    }

    /**
     * Lecture des tâches HORS de la session JPA de la requête. Open-in-view lie un EntityManager
     * au fil de la requête, et Hibernate garde alors la connexion prise par une transaction
     * jusqu'à la FIN de la requête : attendre la sonde (jusqu'à PUBLISH_WAIT_MS) tenait une
     * connexion du pool (10) — une dizaine d'enseignants qui publient l'épuisaient pour tous.
     * Sur un fil de l'exécuteur, la transaction ouvre sa propre session et rend sa connexion.
     * Les refus de validation (InvalidQuizException…) remontent tels quels.
     */
    private List<QuizService.HarnessProbeTask> outsideRequestSession(
            java.util.function.Supplier<List<QuizService.HarnessProbeTask>> read) {
        CompletableFuture<List<QuizService.HarnessProbeTask>> future;
        try {
            future = CompletableFuture.supplyAsync(read, executor);
        } catch (java.util.concurrent.RejectedExecutionException e) {
            throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.UNAVAILABLE);
        }
        try {
            return future.get();
        } catch (ExecutionException e) {
            if (e.getCause() instanceof RuntimeException re) throw re;
            if (e.getCause() instanceof Error err) throw err;
            throw new IllegalStateException(e.getCause());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new HarnessCheckUnavailableException(HarnessCheckUnavailableException.State.UNAVAILABLE);
        }
    }

    private void start(String owner, Job job) {
        try {
            executor.execute(() -> run(owner, job));
        } catch (RuntimeException e) {
            // Exécuteur arrêté (fermeture) : la sonde n'aura pas lieu.
            jobs.remove(owner, job);
            job.done.completeExceptionally(e);
        }
    }

    private void run(String owner, Job job) {
        Throwable failure = null;
        try {
            for (QuizService.HarnessProbeTask task : job.tasks) {
                if (known(task) != null) continue;
                // Pas de plafond de lecture côté core : la tâche attend la fin réelle de la sonde
                // (le budget du serveur), personne n'attend sa réponse HTTP.
                List<ExecutionClient.CaseVerdict> verdicts = executionClient.probe(task.language(),
                        task.startCode(), task.harnesses(), task.timeoutMs(), Long.MAX_VALUE);
                Result result = classify(task, verdicts);
                remember(task, result);
                if (result.diagnostic() != null) break; // la requête refuse : la suite est inutile
            }
        } catch (CodeVerificationUnavailableException e) {
            failure = e;
        } catch (Throwable e) {
            // Tout le reste, Error comprise : terminée en échec, jamais en succès (la requête
            // recréerait sans fin une tâche pour les questions toujours inconnues).
            log.warn("Sonde des harnais en échec : {}", e.toString());
            failure = e;
        } finally {
            // Retirée AVANT d'être terminée : la requête qui se réveille voit le champ libre.
            jobs.remove(owner, job);
            if (failure == null) job.done.complete(null);
            else job.done.completeExceptionally(failure);
        }
    }

    private Result classify(QuizService.HarnessProbeTask task, List<ExecutionClient.CaseVerdict> verdicts) {
        long expiresAt = clock.getAsLong() + RESULT_TTL_MS;
        for (ExecutionClient.CaseVerdict v : verdicts) {
            String diagnostic = HarnessProbeClassifier.blockingDiagnostic(task.language(), task.startCode(),
                    v.passed(), v.detail());
            if (diagnostic != null) return new Result(v.name(), diagnostic, expiresAt);
        }
        return new Result(null, null, expiresAt);
    }

    private Result known(QuizService.HarnessProbeTask task) {
        String key = key(task);
        Result r = results.get(key);
        if (r == null) return null;
        long now = clock.getAsLong();
        if (now >= r.expiresAt()) {
            results.remove(key, r);
            return null;
        }
        // Durée de vie prolongée à chaque lecture : un quiz dont la sonde entière dépasse
        // RESULT_TTL_MS (plusieurs questions au temps limite épuisé) ne perd pas ses premières
        // questions pendant que la tâche finit les dernières.
        results.replace(key, r, new Result(r.caseName(), r.diagnostic(), now + RESULT_TTL_MS));
        return r;
    }

    private void remember(QuizService.HarnessProbeTask task, Result result) {
        if (results.size() >= MAX_RESULTS) {
            long now = clock.getAsLong();
            results.values().removeIf(r -> now >= r.expiresAt());
            if (results.size() >= MAX_RESULTS) results.clear();
        }
        results.put(key(task), result);
    }

    /** Empreinte du contenu sondé d'une question (langage, code de départ, temps limite, harnais). */
    static String key(QuizService.HarnessProbeTask task) {
        try {
            MessageDigest sha = MessageDigest.getInstance("SHA-256");
            update(sha, task.language());
            update(sha, task.startCode());
            update(sha, String.valueOf(task.timeoutMs()));
            for (ExecutionClient.Harness h : task.harnesses()) {
                update(sha, h.name());
                update(sha, h.harnessCode());
            }
            return HexFormat.of().formatHex(sha.digest());
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static void update(MessageDigest sha, String part) {
        byte[] bytes = String.valueOf(part).getBytes(StandardCharsets.UTF_8);
        // Longueur en tête : ("ab","c") et ("a","bc") ne donnent pas la même empreinte.
        sha.update(Integer.toString(bytes.length).getBytes(StandardCharsets.UTF_8));
        sha.update((byte) ':');
        sha.update(bytes);
    }

    static InvalidQuizException refusal(int position, String caseName, String diagnostic) {
        String where = caseName == null ? "Question " + position : "Question " + position + ", cas « " + caseName + " »";
        String text = diagnostic.length() <= MAX_DIAGNOSTIC ? diagnostic : diagnostic.substring(0, MAX_DIAGNOSTIC) + "…";
        return new InvalidQuizException(where + " : ce harnais ne peut noter personne contre le code de "
                + "départ. Corrigez-le avant de publier le quiz (ou enregistrez-le sans le publier).\n\n" + text);
    }
}
