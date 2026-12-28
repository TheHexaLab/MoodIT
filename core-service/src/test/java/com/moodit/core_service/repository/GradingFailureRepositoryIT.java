package com.moodit.core_service.repository;

import static org.assertj.core.api.Assertions.assertThat;

import com.moodit.core_service.model.GradingFailure;
import com.moodit.core_service.service.ExecutionClient;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.LocalDateTime;
import java.util.Comparator;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.stream.Stream;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.transaction.support.TransactionTemplate;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.utility.MountableFile;

/**
 * Compte des échecs sans verdict (#116, S4) écrit par requêtes directes, sur un vrai Postgres
 * (toutes les migrations) : une remise à zéro qui croise un incrément ne fait plus échouer
 * l'une des deux transactions (« expected row count 1 but was 0 » quand elles passaient par
 * une entité chargée).
 */
@Tag("integration")
@Testcontainers
@SpringBootTest
class GradingFailureRepositoryIT {

    @Container
    private static final PostgreSQLContainer<?> POSTGRES = withMigrations(new PostgreSQLContainer<>("postgres:16"));

    private static PostgreSQLContainer<?> withMigrations(PostgreSQLContainer<?> container) {
        try (Stream<Path> files = Files.list(Path.of("..", "db", "migration"))) {
            List<Path> migrations = files.filter(p -> p.getFileName().toString().matches("V\\d+__.*\\.sql"))
                    .sorted(Comparator.comparingInt(
                            p -> Integer.parseInt(p.getFileName().toString().replaceAll("^V(\\d+)__.*", "$1"))))
                    .toList();
            for (int i = 0; i < migrations.size(); i++) {
                container.withCopyFileToContainer(MountableFile.forHostPath(migrations.get(i)),
                        "/docker-entrypoint-initdb.d/%02d-%s".formatted(i, migrations.get(i).getFileName()));
            }
            return container;
        } catch (IOException e) {
            throw new IllegalStateException(e);
        }
    }

    @DynamicPropertySource
    static void datasource(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", POSTGRES::getJdbcUrl);
        registry.add("spring.datasource.username", POSTGRES::getUsername);
        registry.add("spring.datasource.password", POSTGRES::getPassword);
    }

    @Autowired private GradingFailureRepository repository;
    @Autowired private JdbcTemplate jdbc;
    @Autowired private TransactionTemplate tx;
    @MockitoBean private ExecutionClient executionClient;

    private int quizId;
    private int userId;

    @BeforeEach
    void seed() {
        jdbc.update("DELETE FROM grading_failure");
        String suffix = Long.toString(System.nanoTime());
        userId = jdbc.queryForObject("INSERT INTO User_(username, first_name, last_name, email, password_hash)"
                + " VALUES (?, 'É', 'T', ?, 'x') RETURNING id", Integer.class, "u" + suffix, suffix + "@t.ca");
        int courseId = jdbc.queryForObject("INSERT INTO Course(title, code) VALUES ('C', 'C') RETURNING id",
                Integer.class);
        quizId = jdbc.queryForObject("INSERT INTO Quiz(title, course_id) VALUES ('Q', ?) RETURNING id",
                Integer.class, courseId);
    }

    private Integer count() {
        return repository.findById(new GradingFailure.Key(quizId, userId))
                .map(GradingFailure::getNoVerdictCount).orElse(null);
    }

    @Test
    @DisplayName("Insertion, incrément, remise à zéro — et remise à zéro d'une ligne absente sans erreur")
    void ecrituresDirectes() {
        LocalDateTime now = LocalDateTime.now();
        assertThat((int) tx.execute(s -> repository.incrementFor(quizId, userId, now))).isZero();
        assertThat((int) tx.execute(s -> repository.insertFirst(quizId, userId, now))).isEqualTo(1);
        assertThat((int) tx.execute(s -> repository.incrementFor(quizId, userId, now))).isEqualTo(1);
        assertThat(count()).isEqualTo(2);
        assertThat((int) tx.execute(s -> repository.resetFor(quizId, userId))).isEqualTo(1);
        assertThat(count()).isNull();
        assertThat((int) tx.execute(s -> repository.resetFor(quizId, userId))).isZero();
    }

    @Test
    @DisplayName("Ligne lue puis effacée par une autre transaction avant l'incrément : 0 ligne touchée, pas d'erreur")
    void incrementApresRemiseAZeroConcurrente() throws Exception {
        LocalDateTime now = LocalDateTime.now();
        tx.executeWithoutResult(s -> repository.insertFirst(quizId, userId, now));
        CountDownLatch read = new CountDownLatch(1);
        CountDownLatch deleted = new CountDownLatch(1);
        CompletableFuture<Integer> incremented = CompletableFuture.supplyAsync(() -> tx.execute(s -> {
            // Entité chargée dans la session (comme noVerdictFailuresAfter), puis ligne effacée.
            assertThat(repository.findById(new GradingFailure.Key(quizId, userId))).isPresent();
            read.countDown();
            await(deleted);
            return repository.incrementFor(quizId, userId, now);
        }));
        assertThat(read.await(10, TimeUnit.SECONDS)).isTrue();
        tx.executeWithoutResult(s -> repository.resetFor(quizId, userId));
        deleted.countDown();
        assertThat(incremented.get(10, TimeUnit.SECONDS)).isZero();
    }

    private static void await(CountDownLatch latch) {
        try {
            assertThat(latch.await(10, TimeUnit.SECONDS)).isTrue();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException(e);
        }
    }
}
