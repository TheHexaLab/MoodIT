package com.moodit.core_service.service;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

/**
 * Règle BLOQUANT de la publication (#116), portée de deploy/check-compiled-harnesses.py : mêmes
 * cas que ses tests (test_check_compiled_harnesses.py), mêmes verdicts.
 */
class HarnessProbeClassifierTest {

    private static final String PREFIX = "Le harnais ne compile pas contre le code soumis :\n";

    private static String blocking(String language, String start, String detail) {
        return HarnessProbeClassifier.blockingDiagnostic(language, start, false, detail);
    }

    @Test
    @DisplayName("Vrai diagnostic contre une API présente dans le code de départ → bloque, diagnostic rendu")
    void vraiDiagnostic_bloque() {
        String start = "public class Solution { public static int somme(int[] t) { return 0; } }";
        String detail = "Le harnais ne compile pas contre la signature du code soumis :\n"
                + "MooditGrader.java:3: error: cannot find symbol\n  symbol:   method somme(int[])";
        assertThat(blocking("Java", start, detail)).isEqualTo(detail);
        assertThat(blocking("C", "int f(int x) { return x; }", PREFIX + "noteur.c:3:1: error: expected ';'"))
                .isNotNull();
        // Membre PRÉSENT dans le code de départ, invisible au harnais : question cassée.
        assertThat(blocking("Go", "struct Rect { int largeur; };",
                PREFIX + "./noteur.go:9:9: r.largeur undefined (type Rect has no field or method largeur)"))
                .isNotNull();
    }

    @Test
    @DisplayName("Sans code de départ → ne bloque jamais (l'étudiant écrit toute l'API)")
    void sansCodeDeDepart_neBloquePas() {
        String detail = PREFIX + "noteur.c:3:1: error: unknown type name ‘Point’";
        assertThat(blocking("C", "", detail)).isNull();
        assertThat(blocking("C", "  \n", detail)).isNull();
        assertThat(blocking("C", null, detail)).isNull();
        assertThat(blocking("Python", "", "Nom réservé : « print »")).isNull();
        assertThat(blocking("C", "int f;", detail)).isNotNull();
    }

    @Test
    @DisplayName("Réussi, harnais qui a tourné, langage non concerné → ne bloque pas")
    void sansPreuve_neBloquePas() {
        // Code de départ NON vide : chaque règle est exercée, pas le seul court-circuit du vide.
        String start = "int f(int x) { return x; }";
        assertThat(HarnessProbeClassifier.blockingDiagnostic("C", start, true, PREFIX + "x: error")).isNull();
        assertThat(blocking("C", start, "Le harnais a renvoyé faux")).isNull();
        // Le code de départ ne compile pas SEUL : rien n'est prouvé contre le harnais.
        assertThat(blocking("C", start, "Échec de compilation :\nsolution.c:1: error")).isNull();
        assertThat(blocking("C", start, "Échec de compilation : solution.c:1: error")).isNull();
        // Langage sans règle de blocage (ni compilé ni proxifié) ou inconnu.
        assertThat(blocking("SQL", start, PREFIX + "x: error")).isNull();
        assertThat(blocking("Brainfuck", start, PREFIX + "x: error")).isNull();
        assertThat(blocking(null, start, PREFIX + "x: error")).isNull();
        assertThat(blocking("C", start, null)).isNull();
        // Témoin : le même diagnostic, préfixé du harnais, bloque bien.
        assertThat(blocking("C", start, PREFIX + "x: error")).isNotNull();
    }

    @Test
    @DisplayName("Compilation expirée, outil arrêté, compilateur tué, diagnostic vide → ne bloque pas")
    void outilOuCompilateurArretes_neBloquePas() {
        String start = "int f(int x) { return x; }";
        assertThat(blocking("C", start, "Le harnais n'a pas fini de compiler (temps limite)")).isNull();
        assertThat(blocking("Java", start, "Un outil de la notation n'a pas abouti : javap")).isNull();
        for (String stderr : new String[] {
                "gcc: fatal error: Killed signal terminated program cc1\ncompilation terminated.",
                "g++: fatal error: Killed signal terminated program cc1plus\ncompilation terminated.",
                "moodit_noteur: /usr/local/go/pkg/tool/linux_amd64/compile: signal: killed"}) {
            assertThat(blocking("C", start, PREFIX + stderr)).as(stderr).isNull();
        }
        assertThat(blocking("C", start, PREFIX)).isNull();
        assertThat(blocking("C", start, PREFIX + "   \n")).isNull();
        assertThat(blocking("C", start, "Le harnais ne compile pas contre le code soumis")).isNull();
    }

    @Test
    @DisplayName("Squelette à compléter (nom absent du code de départ, ou seulement en commentaire) → ne bloque pas")
    void squeletteACompleter_neBloquePas() {
        String start = "int aide(int x) { return x; }";
        for (String diagnostic : new String[] {
                "MooditGrader.java:3: error: cannot find symbol\n  symbol:   method carre(int)",
                "noteur.c:9:12: error: implicit declaration of function ‘carre’",
                "noteur.cpp:9:12: error: 'carre' was not declared in this scope",
                "noteur.cs(9,20): error CS0117: `Solution' does not contain a definition for `Carre'",
                "./noteur.go:9:9: undefined: Carre",
                "error[E0425]: cannot find function `carre` in this scope",
                "MooditGrader.java:3: error: cannot find symbol\n  symbol:   constructor Cercle(int)",
                "noteur.cpp:9:12: error: ‘class Rect’ has no member named ‘aire’",
                "noteur.cs(9,20): error CS0246: The type or namespace name `Cercle' could not be found",
                "./noteur.go:9:9: r.Aire undefined (type Rect has no field or method Aire)",
                "error[E0599]: no method named `aire` found for struct `Rect` in the current scope",
                "error[E0599]: no function or associated item named `new` found for struct `Rect`",
                "error[E0609]: no field `hauteur` on type `Rect`",
                "error[E0433]: failed to resolve: use of undeclared type `Cercle`"}) {
            assertThat(blocking("C", start, PREFIX + diagnostic)).as(diagnostic).isNull();
        }
        String detail = PREFIX + "./noteur.go:9:9: undefined: carre";
        assertThat(blocking("Go", "// A ecrire : func carre(n int) int\nfunc aide(n int) int { return n }", detail))
                .isNull();
        assertThat(blocking("Go", "/* TODO :\n   func carre(n int) int\n*/\nfunc aide(n int) int { return n }",
                detail)).isNull();
        // Déclarée pour de bon : bloque. Mot entier : « carre » n'est pas dans « carres ».
        assertThat(blocking("Go", "// la fonction carre\nfunc carre(t []int) int { return 0 }", detail)).isNotNull();
        assertThat(HarnessProbeClassifier.hasNameMissingFromStartCode(
                "cannot find function `carre` in this scope", "fn carres() {}")).isTrue();
    }

    @Test
    @DisplayName("Langages à mandataires : seul « Nom réservé » bloque")
    void mandataires_nomReserve() {
        String refusal = "Nom réservé : « print » est employé par le noteur ; renommez la fonction.";
        assertThat(blocking("Python", "def print(): pass", refusal)).isEqualTo(refusal);
        // Code de départ NON vide : la règle « sans Nom réservé, pas de blocage » est exercée.
        assertThat(blocking("Python", "def f(): pass", "AssertionError")).isNull();
        assertThat(blocking("JavaScript", "function f() {}", PREFIX + "x: error")).isNull();
        assertThat(blocking("Python", "def f(): pass", null)).isNull();
    }
}
