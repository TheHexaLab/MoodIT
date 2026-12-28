package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;

import com.zaxxer.hikari.HikariDataSource;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.stream.Stream;
import javax.sql.DataSource;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Tag;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.http.MediaType;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.utility.MountableFile;

/**
 * Une requête d'enregistrement qui ATTEND la sonde des harnais (#116, jusqu'à
 * {@link QuizHarnessGuard#PUBLISH_WAIT_MS}) ne tient aucune connexion du pool. Avec open-in-view,
 * Hibernate garde la connexion prise par une transaction jusqu'à la fin de la requête : lire les
 * tâches sur le fil de la requête en tenait une pendant toute l'attente, et une dizaine
 * d'enseignants qui publient épuisaient le pool (10) pour tous. Vrai contexte Spring, vrai
 * Postgres (toutes les migrations), vraie lecture des tâches ; seule la sonde est simulée,
 * bloquée le temps de compter les connexions actives.
 */
@Tag("integration")
@Testcontainers
@SpringBootTest
@AutoConfigureMockMvc
class QuizHarnessGuardConnectionIT {

    @Container
    private static final PostgreSQLContainer<?> POSTGRES = withMigrations(new PostgreSQLContainer<>("postgres:16"));

    /** Migrations Flyway jouées par docker-entrypoint, dans l'ordre de leur numéro. */
    private static PostgreSQLContainer<?> withMigrations(PostgreSQLContainer<?> container) {
        try (Stream<Path> files = Files.list(Path.of("..", "db", "migration"))) {
            List<Path> migrations = files.filter(p -> p.getFileName().toString().matches("V\\d+__.*\\.sql"))
                    .sorted(java.util.Comparator.comparingInt(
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

    @Autowired private MockMvc mvc;
    @Autowired private DataSource dataSource;
    @MockitoBean private ExecutionClient executionClient;

    @Test
    @DisplayName("Pendant l'attente de la sonde, la requête ne tient aucune connexion du pool")
    void attenteSansConnexion() throws Exception {
        CountDownLatch inProbe = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(executionClient.probe(any(), any(), any(), any(), anyLong())).thenAnswer(inv -> {
            inProbe.countDown();
            release.await(30, TimeUnit.SECONDS);
            return List.of();
        });
        // Langage 6 = C (V2) : question compilée, donc sondée. Cours inexistant : après la sonde,
        // la création échoue, rien n'est écrit — seule l'attente compte ici.
        String body = "{\"title\":\"Q\",\"isPublished\":true,\"questions\":[{\"qType\":\"coding\","
                + "\"language\":{\"id\":6},\"startCode\":\"int f(int x) { return x; }\","
                + "\"testCases\":[{\"name\":\"a\",\"harnessCode\":\"return f(1) == 1;\",\"weight\":1}]}]}";
        Thread request = Thread.ofVirtual().start(() -> {
            try {
                mvc.perform(post("/api/courses/999999/quizzes").header("X-User-Email", "prof.it@test.ca")
                        .contentType(MediaType.APPLICATION_JSON).content(body)).andReturn();
            } catch (Exception ignored) {
                // L'issue de la création n'est pas l'objet du test.
            }
        });
        try {
            assertThat(inProbe.await(30, TimeUnit.SECONDS)).as("la sonde a démarré").isTrue();
            int active = ((HikariDataSource) dataSource).getHikariPoolMXBean().getActiveConnections();
            assertThat(active).as("connexions tenues pendant l'attente").isZero();
        } finally {
            release.countDown();
            request.join(30_000);
        }
    }
}
