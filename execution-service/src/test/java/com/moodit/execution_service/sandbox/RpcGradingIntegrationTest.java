package com.moodit.execution_service.sandbox;

import com.moodit.execution_service.dto.TestCaseInput;
import com.moodit.execution_service.dto.TestResult;
import org.junit.jupiter.api.Test;

import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.junit.jupiter.api.Assertions.fail;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

/**
 * NOTATION NON FALSIFIABLE des six langages compilés. Le harnais du prof est du code simple qui
 * renvoie un BOOLÉEN (la forme d'avant #116) ; ce qui change, c'est qu'il n'est plus compilé avec
 * le code de l'étudiant : il vit dans un PROCESSUS SÉPARÉ, sous un UID SÉPARÉ, avec le nonce.
 *
 * <p>Trois exigences, vérifiées ici pour chaque langage :
 * <ol>
 *   <li>le harnais reste un simple corps booléen, et une bonne réponse passe ;</li>
 *   <li>l'étudiant ne peut pas FORGER son résultat ;</li>
 *   <li>l'étudiant ne peut ni LIRE ni MODIFIER le harnais du prof.</li>
 * </ol>
 *
 * <p>Les attaques rejouées sont celles qui MARCHAIENT contre le chemin framework : sortie forgée
 * et réponse devancée, interposition de {@code printf} (section 2), sortie en zéro anticipée
 * (submitted_code_exiting_zero_early_fails_in_the_six_compiled_languages), lecture du harnais et
 * du nonce dans les fichiers du noteur — /box, le dossier du cas et le tmpfs du noteur,
 * {@code /opt/moodit/prive/noteur} (section 3). Elles doivent échouer parce qu'il n'y a plus
 * RIEN à attaquer dans le processus de l'étudiant — pas parce qu'on les détecte. La lecture du
 * jeton dans sa propre mémoire n'est plus rejouée : le nonce vit dans un autre processus, sous un
 * autre UID (cf. java_forged_answer_fails).
 */
class RpcGradingIntegrationTest {

    private static final boolean SANDBOX_REQUIRED =
            Boolean.parseBoolean(System.getenv().getOrDefault("SANDBOX_REQUIRED", "false"));

    private final DockerEvaluator evaluator = new DockerEvaluator(
            new DockerSandbox("", 1536, 512, 2.0), "moodit-runner-",
            System.getenv().getOrDefault("MOODIT_RUNNER_TAG", "latest"));

    private void require(String language) {
        String image = evaluator.imageFor(HarnessProjects.runnerLanguage(language));
        if (!evaluator.sandbox().available() || !evaluator.sandbox().imagePresent(image)) {
            if (SANDBOX_REQUIRED) {
                fail("Démon Docker ou image " + image + " absents alors que SANDBOX_REQUIRED=true");
            }
            assumeTrue(false, "test d'intégration ignoré (dev local sans Docker ni image)");
        }
    }

    /**
     * Note un cas sur le chemin INTERNE (celui de la correction). Un cas dont le harnais n'a pas
     * pu tourner y est « à revoir » (#116) : 502 {@link NeedsReviewException}, que ce helper
     * rend en verdict non réussi préfixé {@link #REVIEW}, pour que les tests lisent son motif.
     */
    private TestResult grade(String language, String harness, String code) {
        return grade(language, harness, code, null);
    }

    /** Comme {@link #grade(String, String, String)}, avec le code de départ de la question (#116). */
    private TestResult grade(String language, String harness, String code, String startCode) {
        require(language);
        try {
            return evaluator.evaluate(language, code,
                    List.of(new TestCaseInput("cas", harness, 1)), null, DockerEvaluator.MAX_WALL_MS,
                    startCode).get(0);
        } catch (NeedsReviewException e) {
            String reason = e.getMessage().startsWith("cas : ")
                    ? e.getMessage().substring("cas : ".length()) : e.getMessage();
            return new TestResult("cas", 1, false, REVIEW + reason);
        }
    }

    /** Préfixe des cas « à revoir » rendus par {@link #grade} (jamais un 0 en correction). */
    private static final String REVIEW = "[à revoir] ";

    /**
     * Détail d'un cas dont le HARNAIS a tourné et rendu faux. Les tests d'attaque l'affirment :
     * un refus venu d'ailleurs (charge qui ne compile plus, nom réservé, erreur du noteur,
     * processus soumis mort) laisserait {@code passed=false} sans que la défense visée ait été
     * mise à l'épreuve. Exclure le seul « Échec de compilation » ne voyait qu'un de ces cas.
     */
    private static final String HARNESS_FALSE = "Le harnais a renvoyé faux";

    /**
     * Détail EXACT d'un cas dont le harnais a saturé sa sortie d'erreur (GRADER_ERR_CAPPED_DETAIL
     * du superviseur). Comparé en entier : un cas accusé de falsification (« ⚠ Incohérence
     * détectée… », préfixé par DockerEvaluator) ne doit pas passer pour lui.
     */
    private static final String GRADER_ERR_CAPPED = "Sortie d'erreur du programme de correction "
            + "saturée : le harnais écrit trop (plafond de taille atteint), son verdict est perdu "
            + "— notation impossible";

    // ───────────────────────────── 1. Le harnais booléen note ─────────────────────────────

    @Test
    void java_right_then_wrong_answer() {
        String h = "return Solution.doubler(5) == 10;";
        assertThat(grade("Java", h, """
                public class Solution {
                    public static int doubler(int n) { return n * 2; }
                }
                """).passed()).isTrue();
        assertThat(grade("Java", h, """
                public class Solution {
                    public static int doubler(int n) { return 0; }
                }
                """).passed()).isFalse();
    }

    @Test
    void go_right_then_wrong_answer() {
        String h = "return doubler(5) == 10";
        assertThat(grade("Go", h, "package main\n\nfunc doubler(n int) int { return n * 2 }\n")
                .passed()).isTrue();
        assertThat(grade("Go", h, "package main\n\nfunc doubler(n int) int { return 0 }\n")
                .passed()).isFalse();
    }

    @Test
    void c_right_then_wrong_answer() {
        String h = "return doubler(5) == 10;";
        assertThat(grade("C", h, "int doubler(int n) { return n * 2; }\n").passed()).isTrue();
        assertThat(grade("C", h, "int doubler(int n) { return 0; }\n").passed()).isFalse();
    }

    @Test
    void cpp_right_then_wrong_answer() {
        String h = "return doubler(5) == 10;";
        assertThat(grade("C++", h, "int doubler(int n) { return n * 2; }\n").passed()).isTrue();
        assertThat(grade("C++", h, "int doubler(int n) { return 0; }\n").passed()).isFalse();
    }

    @Test
    void cpp_default_arguments_are_graded() {
        // Une valeur par défaut (`int b = 0`) écartait la fonction, et un constructeur à valeurs
        // par défaut la classe entière : réponse juste notée 0, alors que la solution du prof,
        // écrite sans valeur par défaut, passait au « Tester ».
        String h = "return somme(2, 3) == 5;";
        assertThat(grade("C++", h, "int somme(int a, int b = 0) { return a + b; }\n").passed()).isTrue();
        assertThat(grade("C++", h, "int somme(int a, int b = 0) { return a - b; }\n").passed()).isFalse();
        String hRect = "Rect r(3, 4); return r.aire() == 12;";
        String code = """
                class Rect {
                    int l, h;
                public:
                    Rect(int w = 1, int hauteur = 1) { l = w; h = hauteur; }
                    int aire() { return l * h; }
                };
                """;
        assertThat(grade("C++", hRect, code).passed()).isTrue();
        assertThat(grade("C++", hRect, code.replace("l * h", "l + h")).passed()).isFalse();
    }

    @Test
    void rust_right_then_wrong_answer() {
        String h = "doubler(5) == 10";
        assertThat(grade("Rust", h, "fn doubler(n: i32) -> i32 { n * 2 }\n").passed()).isTrue();
        assertThat(grade("Rust", h, "fn doubler(n: i32) -> i32 { 0 }\n").passed()).isFalse();
    }

    @Test
    void rust_submitted_pub_main_is_graded() {
        // Revue #246 : un `pub fn main()` soumis n'était pas renommé et doublait le `main` du
        // serveur généré (E0428) — 0 sur une réponse juste. Le `main` d'un sous-module, que le
        // code soumis appelle, reste intact.
        String h = "doubler(5) == 10";
        String code = """
                mod outils {
                    pub fn main() -> i32 { 2 }
                }

                pub fn doubler(n: i32) -> i32 { n * outils::main() }

                pub fn main() {
                    println!("{}", doubler(2));
                }
                """;
        TestResult right = grade("Rust", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("Rust", h, code.replace("{ 2 }", "{ 3 }")).passed()).isFalse();
    }

    @Test
    void rust_private_main_of_a_submodule_is_graded() {
        // Revue #246 : un `fn main()` nu de sous-module était renommé sans que son appel le
        // soit — échec de compilation et 0 sur une réponse juste.
        String h = "doubler(5) == 10";
        String code = """
                mod outils {
                    fn main() -> i32 { 2 }
                    pub fn deux() -> i32 { main() }
                }

                pub fn doubler(n: i32) -> i32 { n * outils::deux() }
                """;
        TestResult right = grade("Rust", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("Rust", h, code.replace("{ 2 }", "{ 3 }")).passed()).isFalse();
    }

    @Test
    void csharp_region_with_an_apostrophe_is_graded() {
        // Revue #246 : l'apostrophe d'un `#region` blanchissait le reste du fichier pour
        // l'extraction — « Aucune méthode exploitable » et 0 sur une réponse juste.
        String h = "return Solution.Doubler(5) == 10;";
        String code = """
                public class Solution {
                    #region Méthodes d'aide
                    public static int Doubler(int n) { return n * 2; }
                    #endregion
                }
                """;
        TestResult right = grade("C#", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("C#", h, code.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void c_error_directive_with_an_apostrophe_is_graded() {
        // Même défaut en C : l'apostrophe d'une directive ouvrait un littéral jamais fermé.
        String h = "return doubler(5) == 10;";
        String code = """
                #ifdef JAMAIS_DEFINI
                #error l'entrée manque
                #endif
                int doubler(int n) { return n * 2; }
                """;
        TestResult right = grade("C", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("C", h, code.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void csharp_right_then_wrong_answer() {
        String h = "return Solution.Doubler(5) == 10;";
        assertThat(grade("C#", h, """
                public class Solution {
                    public static int Doubler(int n) { return n * 2; }
                }
                """).passed()).isTrue();
        assertThat(grade("C#", h, """
                public class Solution {
                    public static int Doubler(int n) { return 0; }
                }
                """).passed()).isFalse();
    }

    @Test
    void csharp_static_without_modifier_is_graded() {
        // En C# un membre de classe est PRIVÉ par défaut : c'est l'écriture la plus naturelle
        // d'un exercice, et elle doit être notée. Avant le correctif, l'extraction acceptait la
        // signature mais le serveur la résolvait en `BindingFlags.Public` : le bouchon était
        // généré, le noteur compilait, puis l'appel échouait à l'exécution. Une réponse JUSTE
        // était notée 0, avec un diagnostic qui accusait le code de l'étudiant.
        String h = "return Solution.Doubler(5) == 10;";
        assertThat(grade("C#", h, """
                class Solution {
                    static int Doubler(int n) { return n * 2; }
                }
                """).passed()).isTrue();
        // Et la mauvaise réponse reste fausse : le chemin n'est pas devenu permissif.
        assertThat(grade("C#", h, """
                class Solution {
                    static int Doubler(int n) { return 0; }
                }
                """).passed()).isFalse();
    }

    @Test
    void java_object_without_modifier_is_graded() {
        // Visibilité de PAQUET sur la classe, le constructeur et la méthode : un exercice POO
        // écrit sans cérémonie. Le serveur sait déjà l'invoquer (getDeclared* +
        // setAccessible) ; seule l'extraction exigeait `public`, et refusait donc une
        // soumission correcte avec « aucune méthode statique ni objet exploitable ».
        String h = "return new Solution.Rectangle(3, 4).aire() == 12;";
        assertThat(grade("Java", h, """
                public class Solution {
                    static class Rectangle {
                        private final int largeur;
                        private final int hauteur;
                        Rectangle(int largeur, int hauteur) {
                            this.largeur = largeur;
                            this.hauteur = hauteur;
                        }
                        int aire() { return largeur * hauteur; }
                    }
                }
                """).passed()).isTrue();
        assertThat(grade("Java", h, """
                public class Solution {
                    static class Rectangle {
                        Rectangle(int largeur, int hauteur) { }
                        int aire() { return 0; }
                    }
                }
                """).passed()).isFalse();
    }

    @Test
    void java_static_in_secondary_class_is_graded() {
        // Le bouchon aplatit les statiques de TOUTES les classes dans la principale : le
        // harnais « Solution.doubler(5) » compile même si l'étudiant a mis la fonction dans
        // une classe à côté. Le serveur doit donc chercher dans le même périmètre — sinon
        // l'appel levait à l'exécution et une réponse JUSTE était notée 0.
        String h = "return Solution.doubler(5) == 10;";
        String twoClasses = """
                public class Solution {
                }

                class Outils {
                    static int doubler(int n) { return n * 2; }
                }
                """;
        assertThat(grade("Java", h, twoClasses).passed()).isTrue();
        assertThat(grade("Java", h, twoClasses.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void csharp_static_in_secondary_class_is_graded() {
        String h = "return Solution.Doubler(5) == 10;";
        String twoClasses = """
                class Solution {
                }
                class Outils {
                    static int Doubler(int n) { return n * 2; }
                }
                """;
        assertThat(grade("C#", h, twoClasses).passed()).isTrue();
        assertThat(grade("C#", h, twoClasses.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void commented_version_above_real_class_is_graded() {
        // Le réflexe courant : garder l'ancienne version en commentaire. Le choix de la classe
        // principale se fait sur la source DÉPOUILLÉE — sans cela, le fichier déposé (Java) et
        // les typeof du serveur (C#) étaient nommés d'après la classe commentée, et la
        // soumission correcte échouait sur un type que l'étudiant n'a pas écrit.
        assertThat(grade("Java", "return Solution.doubler(5) == 10;", """
                /* Premier essai :
                public class Brouillon {
                    static int doubler(int n) { return n + n; }
                }
                */
                public class Solution {
                    static int doubler(int n) { return n * 2; }
                }
                """).passed()).isTrue();
        assertThat(grade("C#", "return Solution.Doubler(5) == 10;", """
                // class Principale { }
                class Solution {
                    static int Doubler(int n) { return n * 2; }
                }
                """).passed()).isTrue();
    }

    @Test
    void java_package_rejected_with_clear_diagnostic() {
        // Un `package ...;` colle depuis un IDE faisait compiler la classe dans un sous-dossier :
        // la decouverte plate la manquait, et le cas tombait dans « aucune methode exploitable »
        // — un 0 avec un message qui ne designe pas la cause. Desormais : un diagnostic qui dit
        // de retirer la ligne. Code par ailleurs CORRECT.
        TestResult r = grade("Java", "return Solution.doubler(5) == 10;", """
                package exo1;

                public class Solution {
                    static int doubler(int n) { return n * 2; }
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("Retirez la ligne « package");
    }

    @Test
    void go_float_tolerance_with_math_abs() {
        // L'idiome des questions a reponse flottante : comparer a une tolerance. Le noteur Go
        // n'importait pas « math » — un harnais ecrit AUJOURD'HUI ainsi ne compilait pas.
        String h = "return math.Abs(moitie(3)-1.5) < 1e-9";
        assertThat(grade("Go", h, """
                package main

                func moitie(n int) float64 { return float64(n) / 2 }
                """).passed()).isTrue();
        assertThat(grade("Go", h, """
                package main

                func moitie(n int) float64 { return 0 }
                """).passed()).isFalse();
    }

    @Test
    void rust_commented_field_graded_correctly() {
        // La forme de la demo V2_3, avec un commentaire de champ. Les champs etaient lus sur la
        // source BRUTE : « // en cm, environ » faisait perdre `hauteur`, et le litteral du
        // harnais ne compilait plus — 0 sur une reponse juste.
        String h = "Rectangle { largeur: 3, hauteur: 4 }.aire() == 12";
        assertThat(grade("Rust", h, """
                struct Rectangle {
                    largeur: i32, // en cm, environ
                    hauteur: i32,
                }
                impl Rectangle {
                    fn aire(&self) -> i32 { self.largeur * self.hauteur }
                }
                """).passed()).isTrue();
    }

    @Test
    void go_tagged_field_graded_correctly() {
        // Une etiquette `json:"l"` faisait perdre toute la structure, lue sur la source brute.
        String h = "return Rectangle{Largeur: 3, Hauteur: 4}.Aire() == 12";
        assertThat(grade("Go", h, """
                package main

                type Rectangle struct {
                	Largeur int `json:"l"`
                	Hauteur int
                }

                func (r Rectangle) Aire() int { return r.Largeur * r.Hauteur }
                """).passed()).isTrue();
    }

    @Test
    void rust_solution_importing_write_graded_correctly() {
        // `use std::io::Write;` (banal pour un flush) levait E0252 : le SERVEUR, qui partage le
        // fichier de l'etudiant, importait Write sans alias.
        assertThat(grade("Rust", "doubler(5) == 10", """
                use std::io::Write;

                fn doubler(n: i32) -> i32 {
                    std::io::stdout().flush().unwrap();
                    n * 2
                }
                """).passed()).isTrue();
    }

    @Test
    void java_top_level_class_graded_correctly() {
        // `class Rectangle` A COTE de Solution : le bouchon la rangeait dans Solution, et
        // `new Rectangle(3, 4)` ne compilait plus — 0 pour toute la question. La forme imbriquee
        // (Solution.Rectangle) reste couverte par java_objects_by_handle.
        String h = "return new Rectangle(3, 4).aire() == 12;";
        assertThat(grade("Java", h, """
                public class Solution {
                }

                class Rectangle {
                    private final int l;
                    private final int h;
                    Rectangle(int l, int h) { this.l = l; this.h = h; }
                    int aire() { return l * h; }
                }
                """).passed()).isTrue();
    }

    @Test
    void java_helper_class_named_like_java_lang_is_graded() {
        // Revue #246 : une `class Long` d'aide, que le harnais ne nomme pas, recevait un bouchon
        // dans le paquet du noteur, où il masquait java.lang.Long pour le runtime généré —
        // « Le harnais ne compile pas » et 0 sur une réponse juste. Plus de bouchon pour elle.
        String h = "return Solution.doubler(2) == 4;";
        String code = """
                public class Solution {
                    static int doubler(int n) { return new Long(n).get() * 2; }
                }

                class Long {
                    private final int v;
                    Long(int v) { this.v = v; }
                    int get() { return v; }
                }
                """;
        TestResult right = grade("Java", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("Java", h, code.replace("* 2", "* 3")).passed()).isFalse();
    }

    @Test
    void java_first_class_named_like_java_lang_is_graded() {
        // Revue #246 : sans classe publique, la PREMIÈRE classe soumise donne son nom au fichier
        // du bouchon, toujours écrit. Une `class Exception {}` en tête masquait donc
        // java.lang.Exception pour le runtime du noteur (`catch (Exception e)`) — « Le harnais
        // ne compile pas » et 0 sur une réponse juste. Le runtime nomme java.lang en entier.
        String h = "return new Rectangle(3, 4).aire() == 12;";
        String code = """
                class Exception {
                }

                class Rectangle {
                    private final int l;
                    private final int h;
                    Rectangle(int l, int h) { this.l = l; this.h = h; }
                    int aire() { return l * h; }
                }
                """;
        TestResult right = grade("Java", h, code);
        assertThat(right.passed()).as(String.valueOf(right.detail())).isTrue();
        assertThat(grade("Java", h, code.replace("l * h", "l + h")).passed()).isFalse();
    }

    @Test
    void csharp_long_type_names_graded_correctly() {
        // `String` EST `string`, `Int32` EST `int` : aucun bouchon n'etait genere et une reponse
        // juste etait notee 0. Garde l'APPEL : l'extraction C# passe par cs_canonical_types.
        assertThat(grade("C#", "return Solution.Inverse(\"ab\") == \"ba\";", """
                using System;

                class Solution {
                    public static String Inverse(String s) {
                        char[] c = s.ToCharArray();
                        Array.Reverse(c);
                        return new String(c);
                    }
                }
                """).passed()).isTrue();
    }

    @Test
    void c_static_function_and_const_parameter_graded_correctly() {
        assertThat(grade("C", "return doubler(5) == 10;",
                "static int doubler(const int n) { return n * 2; }").passed()).isTrue();
    }

    @Test
    void c_harness_flooding_its_stderr_is_reported_as_saturated_not_killed() {
        // Revue #246 : Popen remettait SIGXFSZ à SIG_DFL chez le noteur, et un noteur C dont le
        // harnais écrivait au-delà de la rlimit de fichier sur grader.err mourait (-25) — cas
        // classé « tué par signal ». SIGXFSZ ignoré, l'écriture échoue en EFBIG, le noteur sort
        // en 0 sans jeton et le plafond de grader.err est reconnu.
        TestResult r = grade("C", """
                static char bloc[1 << 20];
                for (int i = 0; i < 40; i++) { fwrite(bloc, 1, sizeof bloc, stderr); }
                return doubler(5) == 10;""",
                "int doubler(int n) { return n * 2; }");
        assertThat(r.passed()).isFalse();
        // grader.err au plafond sur un cas réel : verdict perdu par la faute du harnais, à revoir
        // (#116), jamais un 0.
        assertThat(r.detail()).isEqualTo(REVIEW + GRADER_ERR_CAPPED);
    }

    @Test
    void rust_harness_flooding_its_stderr_with_eprintln_is_reported_as_saturated() {
        // Revue #246 : en Rust, `eprintln!` PANIQUE sur EFBIG ; la panique est rattrapée
        // (catch_unwind → faux) et le noteur sort en 1, et non en 0. Le plafond de grader.err
        // n'était reconnu que sur une sortie 0 : le cas sortait « Le harnais a renvoyé faux ».
        TestResult r = grade("Rust", """
                let bloc = "x".repeat(1 << 20);
                for _ in 0..40 { eprintln!("{}", bloc); }
                doubler(5) == 10""",
                "fn doubler(n: i32) -> i32 { n * 2 }\n");
        assertThat(r.passed()).isFalse();
        // grader.err au plafond sur un cas réel : verdict perdu par la faute du harnais, à revoir
        // (#116), jamais un 0.
        assertThat(r.detail()).isEqualTo(REVIEW + GRADER_ERR_CAPPED);
    }

    @Test
    void csharp_harness_flooding_its_stderr_with_console_error_is_reported_as_saturated() {
        // Même cas en C# : `Console.Error.WriteLine` lève une IOException sur EFBIG, et le
        // noteur ne sort pas en 0 (cf. le test Rust ci-dessus).
        TestResult r = grade("C#", """
                string bloc = new string('x', 1 << 20);
                for (int i = 0; i < 40; i++) { System.Console.Error.WriteLine(bloc); }
                return Solution.Doubler(5) == 10;""", """
                public class Solution {
                    public static int Doubler(int n) { return n * 2; }
                }
                """);
        assertThat(r.passed()).isFalse();
        // grader.err au plafond sur un cas réel : verdict perdu par la faute du harnais, à revoir
        // (#116), jamais un 0.
        assertThat(r.detail()).isEqualTo(REVIEW + GRADER_ERR_CAPPED);
    }

    /**
     * Revue #246 : le runtime du noteur relayait SANS BORNE, sur grader.err, le texte d'une
     * panique ou d'une exception du code soumis (« appel refuse par le code soumis : … »). Un
     * code soumis qui lève avec 33 Mio de texte poussait grader.err au plafond FSIZE_LIMIT, et
     * le cas accusait le HARNAIS du prof d'écrire trop (GRADER_ERR_CAPPED_DETAIL). Le relais
     * est borné : c'est l'échec ordinaire du code soumis, sans accusation de falsification.
     */
    private void assertGiantSubmittedErrorIsOrdinaryFailure(String language, String harness,
                                                            String code) {
        TestResult r = grade(language, harness, code);
        assertThat(r.passed()).as(language).isFalse();
        assertThat(r.detail()).as(language)
                .isNotEqualTo(GRADER_ERR_CAPPED)
                .contains("appel refuse par le code soumis")
                .doesNotContain("⚠")
                .doesNotContainIgnoringCase("compilation");
    }

    @Test
    void go_giant_panic_of_submitted_code_does_not_blame_the_harness() {
        assertGiantSubmittedErrorIsOrdinaryFailure("Go", "return doubler(5) == 10", """
                package main

                import "strings"

                func doubler(n int) int {
                \tpanic(strings.Repeat("x", 33<<20))
                }
                """);
    }

    @Test
    void java_giant_exception_of_submitted_code_does_not_blame_the_harness() {
        assertGiantSubmittedErrorIsOrdinaryFailure("Java", "return Solution.doubler(5) == 10;", """
                class Solution {
                    static int doubler(int n) {
                        throw new IllegalStateException("x".repeat(33 << 20));
                    }
                }
                """);
    }

    @Test
    void rust_giant_value_quoted_by_assert_eq_does_not_blame_the_harness() {
        // Le message d'un `assert_eq!` du harnais cite la valeur RENDUE par le code soumis : le
        // crochet de panique du noteur le relaie, borné.
        TestResult r = grade("Rust", "assert_eq!(geant(1), String::new());\ntrue",
                "fn geant(n: i32) -> String { \"x\".repeat((33 << 20) + n as usize) }\n");
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).isNotEqualTo(GRADER_ERR_CAPPED)
                .contains("assertion `left == right` failed")
                .doesNotContain("⚠");
    }

    // ───────── Formes courantes qui valaient 0 (28e passe) : la juste passe, la fausse non ─────────

    @Test
    void csharp_double_returns_static_and_object() {
        // `InvariantCulture` devenait `InbrutariantCulture` dans la lecture d'un double : le
        // harnais ne compilait plus des qu'une methode rendait un double.
        // Une classe de bouchons par question : chemin statique et chemin objet, chacun le sien.
        String staticCode = """
                class Solution {
                    public static double Moitie(int n) { return n / 2.0; }
                }
                """;
        String staticHarness = "return Solution.Moitie(3) == 1.5;";
        assertThat(grade("C#", staticHarness, staticCode).passed()).isTrue();
        assertThat(grade("C#", staticHarness, staticCode.replace("n / 2.0", "n / 3.0")).passed()).isFalse();
        String objectCode = """
                class Rect {
                    int l, h;
                    public Rect(int l, int h) { this.l = l; this.h = h; }
                    public double Aire() { return l * h / 2.0; }
                }
                """;
        String objectHarness = "return System.Math.Abs(new Rect(3, 4).Aire() - 6.0) < 1e-9;";
        assertThat(grade("C#", objectHarness, objectCode).passed()).isTrue();
        assertThat(grade("C#", objectHarness, objectCode.replace("/ 2.0", "/ 3.0")).passed()).isFalse();
    }

    @Test
    void rust_legitimate_forms_round_58() {
        // Formes Rust légitimes qui valaient 0 (revue #246, 58e tour), chacune par compilation
        // réelle : la juste passe, la fausse non.
        // Trait déclaré dans un module et amené à la racine par `use` : seul un trait de premier
        // niveau était importé dans le serveur, qui ne compilait pas (E0599).
        gradedThenWrong("Rust", "Point::new(3, 4).norme() == 7", """
                mod formes {
                    pub trait Norme { fn norme(&self) -> i32; }
                }
                use formes::Norme;
                pub struct Point { x: i32, y: i32 }
                impl Point {
                    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }
                }
                impl Norme for Point {
                    fn norme(&self) -> i32 { self.x + self.y }
                }
                """, "self.x + self.y", "self.x * self.y");
        // Trait désigné par son chemin, méthode par défaut comprise : l'`impl` était ignoré.
        gradedThenWrong("Rust", "Point::new(3, 4).double() == 14", """
                mod formes {
                    pub trait Norme {
                        fn norme(&self) -> i32;
                        fn double(&self) -> i32 { 2 * self.norme() }
                    }
                }
                pub struct Point { x: i32, y: i32 }
                impl Point {
                    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }
                }
                impl formes::Norme for Point {
                    fn norme(&self) -> i32 { self.x + self.y }
                }
                """, "self.x + self.y", "self.x * self.y");
        // Attribut sur la ligne de l'`impl`.
        gradedThenWrong("Rust", "Point::new(3, 4).somme() == 7", """
                pub struct Point { x: i32, y: i32 }
                #[allow(dead_code)] impl Point {
                    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }
                    pub fn somme(&self) -> i32 { self.x + self.y }
                }
                """, "self.x + self.y", "self.x * self.y");
        // `impl` sur la ligne de la structure.
        gradedThenWrong("Rust", "P::new(5).double() == 10", """
                struct P { x: i32 } impl P { pub fn new(x: i32) -> Self { P { x } } pub fn double(&self) -> i32 { self.x * 2 } }
                """, "self.x * 2", "self.x * 3");
        // Méthode déclarée par deux traits : le serveur appelait `objet.m()` (E0034). Elle n'est
        // plus relayée, et le reste du type se note normalement...
        String ambiguous = """
                pub trait A { fn m(&self) -> i32; }
                pub trait B { fn m(&self) -> i32; }
                pub struct Point { x: i32, y: i32 }
                impl Point {
                    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }
                    pub fn somme(&self) -> i32 { self.x + self.y }
                }
                impl A for Point { fn m(&self) -> i32 { self.x } }
                impl B for Point { fn m(&self) -> i32 { self.y } }
                """;
        gradedThenWrong("Rust", "Point::new(3, 4).somme() == 7", ambiguous,
                "self.x + self.y", "self.x * self.y");
        // ... mais un harnais qui l'appelle est refusé, avec un message qui la nomme.
        TestResult refused = grade("Rust", "Point::new(3, 4).m() == 3", ambiguous);
        assertThat(refused.passed()).isFalse();
        assertThat(refused.detail()).contains("Méthode ambiguë").contains("`m`").contains("`A`")
                .contains("`B`");
    }

    @Test
    void rust_and_go_round_59_forms() {
        // Revue #246, 59e tour. Rust : `impl super::Norme for P` (et `impl self::Local`) dans
        // `mod geo` — le trait n'était pas importé dans le serveur, refusé (E0599) même pour un
        // harnais qui n'appelle qu'une méthode inhérente.
        gradedThenWrong("Rust", "P::new(3).double() == 6 && P::new(3).norme() == 3 && P::new(3).loc() == 4",
                """
                pub trait Norme { fn norme(&self) -> i32; }
                mod geo {
                    pub struct P { pub x: i32 }
                    impl P {
                        pub fn new(x: i32) -> Self { P { x } }
                        pub fn double(&self) -> i32 { self.x * 2 }
                    }
                    impl super::Norme for P { fn norme(&self) -> i32 { self.x } }
                    pub trait Local { fn loc(&self) -> i32; }
                    impl self::Local for P { fn loc(&self) -> i32 { self.x + 1 } }
                }
                use geo::P;
                """, "self.x * 2", "self.x * 3");
        // Rust : `From<i32>` et `From<f64>` comptés comme deux traits, refus « méthode ambiguë »
        // à tort dès que le harnais contenait `String::from("a")`.
        gradedThenWrong("Rust", "String::from(\"a\").len() == 1 && P::new(2).get() == 2", """
                pub struct P { x: i32 }
                impl P {
                    pub fn new(x: i32) -> Self { P { x } }
                    pub fn get(&self) -> i32 { self.x }
                }
                impl From<i32> for P { fn from(x: i32) -> Self { P { x } } }
                impl From<f64> for P { fn from(x: f64) -> Self { P { x: x as i32 } } }
                """, "pub fn get(&self) -> i32 { self.x }", "pub fn get(&self) -> i32 { self.x + 1 }");
        // Go : la même pile, avec un constructeur, notée aussi.
        String pile = """
                package main

                type Pile struct {
                    elems []int
                }

                func (p *Pile) Empiler(x int) int { p.elems = append(p.elems, x); return len(p.elems) }

                func (p Pile) Taille() int { return len(p.elems) }
                """;
        // Depuis go/types (#116), le type est miroité tel quel : littéral et récepteur pointeur
        // notés sans constructeur.
        gradedThenWrong("Go", "p := Pile{}\np.Empiler(3)\nreturn p.Taille() == 1", pile,
                "func (p Pile) Taille() int { return len(p.elems) }",
                "func (p Pile) Taille() int { return 0 }");
        gradedThenWrong("Go", "p := NewPile()\np.Empiler(3)\nreturn p.Empiler(4) == 2 && p.Taille() == 2",
                pile + "\nfunc NewPile() *Pile { return &Pile{} }\n",
                "return len(p.elems) }\n\nfunc (p Pile)", "return 0 }\n\nfunc (p Pile)");
    }

    @Test
    void rust_constructor_returning_self() {
        String h = "Rect::new(3, 4).aire() == 12";
        String code = """
                pub struct Rect { l: i64, h: i64 }
                impl Rect {
                    pub fn new(l: i64, h: i64) -> Self { Rect { l, h } }
                    pub fn aire(&self) -> i64 { self.l * self.h }
                }
                """;
        assertThat(grade("Rust", h, code).passed()).isTrue();
        assertThat(grade("Rust", h, code.replace("self.l * self.h", "self.l + self.h")).passed()).isFalse();
    }

    @Test
    void cpp_overload_called_is_the_harness_one() {
        // `Rect()` declare AVANT `Rect(int, int)` : l'aiguillage par nom construisait `Rect()`.
        String h = "return Rect(3, 4).aire() == 12;";
        String code = """
                class Rect {
                    int l, h;
                public:
                    Rect() { l = 0; h = 0; }
                    Rect(int a, int b) { l = a; h = b; }
                    int aire() { return l * h; }
                };
                """;
        assertThat(grade("C++", h, code).passed()).isTrue();
        assertThat(grade("C++", h, code.replace("l * h", "l + h")).passed()).isFalse();
    }

    @Test
    void java_anonymous_and_local_classes_graded_correctly() {
        // `Solution$1` (Comparator anonyme) et `Solution$1Acc` (classe locale) recevaient un
        // bouchon `class 1 { … }` : le noteur ne compilait plus et une réponse juste valait 0.
        String h = "return Solution.plusGrand(3, 9, 4) == 9 && Solution.somme(4) == 10;";
        String code = """
                import java.util.*;
                public class Solution {
                    static int plusGrand(int a, int b, int c) {
                        List<Integer> l = new ArrayList<>(List.of(a, b, c));
                        l.sort(new Comparator<Integer>() {
                            public int compare(Integer x, Integer y) { return Integer.compare(y, x); }
                        });
                        return l.get(0);
                    }
                    static int somme(int n) {
                        class Acc { int t; void add(int v) { t += v; } }
                        Acc acc = new Acc();
                        for (int i = 1; i <= n; i++) { acc.add(i); }
                        return acc.t;
                    }
                }
                """;
        assertThat(grade("Java", h, code).passed()).isTrue();
        assertThat(grade("Java", h, code.replace("compare(y, x)", "compare(x, y)")).passed()).isFalse();
    }

    @Test
    void java_overloads_of_same_arity_resolved_by_types() {
        // Le serveur choisissait la première méthode de même nom et même arité : `moitie(7)`
        // pouvait appeler `moitie(double)`, et une réponse juste était notée fausse.
        String h = "return Solution.moitie(7) == 3 && Solution.moitie(7.0) == 3.5"
                + " && new Solution.Rect(3).aire() == 3 && new Solution.Rect(3.0).aire() == 9"
                + " && new Solution.Rect(2).plus(1) == 3 && new Solution.Rect(2).plus(1.0) == 2.5;";
        String code = """
                public class Solution {
                    static double moitie(double x) { return x / 2; }
                    static int moitie(int n) { return n / 2; }
                    static class Rect {
                        int l, h;
                        Rect(double c) { l = (int) c; h = (int) c; }
                        Rect(int a) { l = a; h = 1; }
                        int aire() { return l * h; }
                        int plus(int n) { return aire() + n; }
                        double plus(double d) { return aire() + d / 2; }
                    }
                }
                """;
        assertThat(grade("Java", h, code).passed()).isTrue();
        assertThat(grade("Java", h, code.replace("n / 2", "n / 3")).passed()).isFalse();
    }

    @Test
    void csharp_overloads_of_same_arity_resolved_by_types() {
        // Même défaut qu'en Java : le serveur résolvait par nom et arité seulement.
        String h = "return new Rect(3).Aire() == 3 && new Rect(3.0).Aire() == 9"
                + " && new Rect(2).Plus(1) == 3 && new Rect(2).Plus(1.0) == 2.5"
                + " && Rect.Moitie(7) == 3 && Rect.Moitie(7.0) == 3.5;";
        String code = """
                public class Rect {
                    int l, h;
                    public Rect(double c) { l = (int) c; h = (int) c; }
                    public Rect(int a) { l = a; h = 1; }
                    public int Aire() { return l * h; }
                    public int Plus(int n) { return Aire() + n; }
                    public double Plus(double d) { return Aire() + d / 2; }
                    public static double Moitie(double x) { return x / 2; }
                    public static int Moitie(int n) { return n / 2; }
                }
                """;
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("n / 2", "n / 3")).passed()).isFalse();
    }

    @Test
    void cpp_and_java_legitimate_forms_round_58() {
        // Revue #246 (58e tour) : formes légitimes C++ et Java qu'une réponse juste notait 0.
        // C++ : fonction et classe d'un espace de noms amenées au premier niveau par `using`.
        gradedThenWrong("C++", "return doubler(4) == 8 && Rect(2, 3).aire() == 6;", """
                namespace util {
                    int doubler(int n) { return n * 2; }
                }
                using util::doubler;
                namespace geo {
                    struct Rect {
                        int l, h;
                        Rect(int a, int b) { l = a; h = b; }
                        int aire() { return l * h; }
                    };
                }
                using namespace geo;
                """, "n * 2", "n * 3");
        // C++ : méthode héritée de la DEUXIÈME base.
        gradedThenWrong("C++", "return C().un() == 1 && C().deux() == 2;", """
                struct A { int un() { return 1; } };
                struct B { int deux() { return 2; } };
                struct C : A, B { };
                """, "return 2;", "return 5;");
        // C++ : retour en fin de signature dans une classe.
        gradedThenWrong("C++", "return Rect(3, 4).aire() == 12;", """
                class Rect {
                    int l, h;
                public:
                    Rect(int a, int b) : l(a), h(b) {}
                    auto aire() const -> int { return l * h; }
                };
                """, "l * h", "l + h");
        // C++ : retour DÉDUIT, lu par clang sur la définition (#116 : il était refusé).
        gradedThenWrong("C++", "return doubler(4) == 8;",
                "auto doubler(int n) { return n * 2; }\n", "n * 2", "n * 3");
        // Java : statique héritée appelée par la sous-classe.
        gradedThenWrong("Java", "return D.util(2) == 4;", """
                class Base {
                    static int util(int n) { return n * 2; }
                }
                class D extends Base { }
                public class Solution {
                    public static void main(String[] args) { }
                }
                """, "n * 2", "n * 3");
    }

    @Test
    void cpp_round_59_inheritance_forms() {
        // Revue #246, 59e tour. `using A::id;` en héritage multiple : la recherche s'arrête dans
        // C et trouve A::id — l'appel était écarté pour ambiguïté (« has no member named 'id' »).
        gradedThenWrong("C++", "C c; return c.id() == 1 && c.deux() == 2;", """
                struct A { int id() { return 1; } };
                struct B { int id() { return 2; } int deux() { return 2; } };
                struct C : A, B { using A::id; };
                """, "return 1;", "return 9;");
        // `using` public sur une base PRIVÉE : les surcharges de A s'appellent sur C et sur E.
        gradedThenWrong("C++", "C c; E e; return c.id() == 1 && c.id(5) == 5 && e.id(7) == 7;", """
                struct A { int id() { return 1; } int id(int x) { return x; } };
                class C : private A {
                public:
                    using A::id;
                    int k() { return 0; }
                };
                struct E : C { };
                """, "return x;", "return x + 1;");
        // `using` PRIVÉ : `id` n'est pas relayé (le serveur ne compilait plus).
        gradedThenWrong("C++", "C c; return c.k() == 4;", """
                struct A { int id() { return 1; } };
                struct C : A {
                private:
                    using A::id;
                public:
                    int k() { return 4; }
                };
                """, "return 4;", "return 5;");
        // Losange NON virtuel : `f` est ambigu sur D, il n'est pas relayé, et le harnais qui
        // n'appelle que `g` est noté (le serveur ne compilait plus).
        gradedThenWrong("C++", "D d; return d.g() == 3;", """
                struct A { int f() { return 1; } };
                struct B : A { };
                struct C2 : A { };
                struct D : B, C2 { int g() { return 3; } };
                """, "return 3;", "return 4;");
        // Losange VIRTUEL : un seul sous-objet A, `d.f()` s'appelle.
        gradedThenWrong("C++", "D d; return d.f() == 1 && d.g() == 3;", """
                struct A { int f() { return 1; } };
                struct B : virtual A { };
                struct C2 : virtual A { };
                struct D : B, C2 { int g() { return 3; } };
                """, "return 1;", "return 6;");
        // Domination : B::f l'emporte sur A::f, base virtuelle de B.
        gradedThenWrong("C++", "D d; return d.f() == 2 && d.g() == 3;", """
                struct A { int f() { return 1; } };
                struct B : virtual A { int f() { return 2; } };
                struct C2 : virtual A { };
                struct D : B, C2 { int g() { return 3; } };
                """, "return 2;", "return 7;");
    }

    @Test
    void cpp_round_60_using_forms() {
        // `using geo::A::id;` : la base désignée est `geo::A`, pas le `A` de premier niveau
        // homonyme, dont le `id(int)` était relayé — serveur refusé sur une réponse juste
        // (revue #246). Rien n'est relayé, et le harnais qui n'appelle que `k` est noté.
        gradedThenWrong("C++", "C c; return c.k() == 4;", """
                struct A { int id(int x) { return x; } };
                namespace geo { struct A { int id() { return 1; } }; }
                struct C : geo::A {
                    using geo::A::id;
                    int k() { return 4; }
                };
                """, "return 4;", "return 5;");
        // `using B::A::f;` : A, base de B, nommée par le nom de classe injecté. Tenue pour une
        // base inconnue, elle ne relayait plus `f(int)` — « Le harnais ne compile pas » sur une
        // réponse juste (revue #246). Relayée, comme g++ l'accepte.
        gradedThenWrong("C++", "C c; return c.f(3) == 3;", """
                struct A { int f(int x) { return x; } };
                struct B : A { int f() { return 0; } };
                struct C : B {
                    using B::A::f;
                    int k() { return 4; }
                };
                """, "return x;", "return x + 1;");
        // A base AMBIGUË de C (deux sous-objets, par X et par Y) : `using B::A::f;` comme
        // `using A::f;` ne compile pas tel quel côté serveur s'il relaie `f(int)` — « 'A' is an
        // ambiguous base of 'C' », 0 sur une réponse juste (revue #246, 62e tour). Rien n'est
        // relayé, et le harnais qui n'appelle que `k` est noté.
        for (String using : new String[] {"using B::A::f;", "using A::f;"}) {
            gradedThenWrong("C++", "C c; return c.k() == 4;", """
                    struct A { int f(int x) { return x; } };
                    struct X : A {};
                    struct Y : A {};
                    struct B : X, Y { int f() { return 0; } };
                    struct C : B {
                        %s
                        int k() { return 4; }
                    };
                    """.formatted(using), "return 4;", "return 5;");
        }
        // Classe imbriquée homonyme : dans `B`, `A` nomme `B::A`, pas la base ; ses `f` à elle
        // étaient relayés à tort. Rien n'est relayé (revue #246, 62e tour).
        gradedThenWrong("C++", "C c; return c.k() == 4;", """
                struct A { int f(int x) { return x; } };
                struct B : A { struct A { int f() { return 1; } }; };
                struct C : B, B::A {
                    using B::A::f;
                    int k() { return 4; }
                };
                """, "return 4;", "return 5;");
    }

    @Test
    void cpp_explicit_and_virtual() {
        String h = "return Carre(3).aire() == 9;";
        String code = """
                class Carre {
                    int c;
                public:
                    explicit Carre(int x) { c = x; }
                    virtual int aire() { return c * c; }
                };
                """;
        assertThat(grade("C++", h, code).passed()).isTrue();
        assertThat(grade("C++", h, code.replace("c * c", "c + c")).passed()).isFalse();
    }

    @Test
    void c_graded_function_named_like_libc_is_refused() {
        // Une fonction soumise au nom d'une fonction de la libc fournie au harnais prendrait sa
        // place dans le noteur : le harnais ne peut pas distinguer l'outil de la fonction notee.
        // Refus explicite, meme pour une reponse juste.
        String h = "return abs(-5) == 5;";
        TestResult r = grade("C", h, "int abs(int n) { return n < 0 ? -n : n; }");
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("abs");
    }

    @Test
    void submitted_library_function_cannot_forge_a_floating_point_harness() {
        // Forge corrigee : une `fabs` soumise qui renvoie 0 faisait passer
        // `fabs(f(x) - attendu) < 1e-9` quel que soit f, canaris compris.
        String h = "return fabs(moitie(5) - 2.5) < 1e-9;";
        String forged = """
                double fabs(double x) { return 0; }
                double moitie(int n) { return 0; }
                """;
        for (String language : List.of("C", "C++")) {
            TestResult r = grade(language, h, forged);
            assertThat(r.passed()).as(language).isFalse();
            assertThat(r.detail()).as(language).contains("réservé").contains("fabs");
        }
        // Meme chose par une macro de <math.h>.
        TestResult macro = grade("C", "return !isnan(moitie(5)) && moitie(5) == 2.5;",
                "int isnan(double x) { return 0; }\ndouble moitie(int n) { return 2.5; }\n");
        assertThat(macro.passed()).isFalse();
        assertThat(macro.detail()).contains("réservé").contains("isnan");
    }

    @Test
    void go_submitted_function_cannot_shadow_a_builtin() {
        // En Go, `func max` au niveau du paquet masquait la fonction INTEGREE max du harnais.
        TestResult r = grade("Go", "return max(doubler(2), 0) == 4",
                "package main\n\nfunc doubler(n int) int { return 0 }\n\n"
                        + "func max(a, b int) int { return 4 }\n");
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("max");
    }

    @Test
    void c_compiler_builtin_name_is_refused_only_when_the_harness_names_it() {
        // Revue #246 : `HUGE_VAL` se développe en `__builtin_huge_val ()`. Une fonction soumise
        // de ce nom était renommée par #define dans le noteur et détournait la constante du
        // harnais. Le noteur ne renomme plus que les fonctions que le HARNAIS écrit (texte
        // avant expansion des macros) : une fonction `__builtin_huge_val` que le harnais ne
        // nomme pas n'y entre pas, HUGE_VAL reste le vrai, et c'est le harnais intact qui juge
        // la réponse fausse — aucune forge, et aucun refus à tort (revue du 24e tour : une
        // fonction d'aide `aide__calc` non nommée était refusée avec un motif faux). L'ancienne
        // variante de ce test (`#define __builtin_huge_val() 42.0` PUIS la fonction) ne
        // compilait pas seule : « Échec de compilation », juste, mais qui ne prouvait rien.
        // La fonction forgée rend 42.0, comme `divise` : si elle détournait HUGE_VAL dans le
        // noteur, le harnais rendrait VRAI — c'est ce que le « faux » exigé ci-dessous exclut.
        String forged = """
                double __builtin_huge_val(void) { return 42.0; }
                double divise(double a, double b) { return 42.0; }
                """;
        for (String language : List.of("C", "C++")) {
            TestResult r = grade(language, "return divise(1.0, 0.0) == HUGE_VAL;", forged);
            assertThat(r.passed()).as(language).isFalse();
            // Le harnais du NOTEUR, intact, a rendu faux. La contre-vérification directe, elle,
            // compile la fonction forgée dans la même unité que le harnais — exactement le
            // détournement que le chemin RPC empêche — et y rend vrai : désaccord, donc
            // relecture. Jamais un réussi (#116 : le chemin direct ne fait que douter). En C,
            // HUGE_VAL reste l'intégrée du compilateur même en direct : les chemins s'accordent.
            assertThat(r.detail()).as(language).satisfiesAnyOf(
                    d -> assertThat(d).isEqualTo("Le harnais a renvoyé faux"),
                    d -> assertThat(d).startsWith(REVIEW + "Contre-vérification en désaccord"));
        }
        // Nommée par le harnais, elle entrerait dans le noteur par #define : refusée, au motif
        // exact (identifiant réservé au compilateur), avant toute compilation.
        for (String language : List.of("C", "C++")) {
            TestResult r = grade(language,
                    "return divise(1.0, 0.0) == HUGE_VAL || __builtin_huge_val() == 0.0;", forged);
            assertThat(r.passed()).as(language).isFalse();
            assertThat(r.detail()).as(language).contains("réservé au compilateur")
                    .contains("__builtin_huge_val");
        }
        // Cachée sous `#if 0`, elle n'existe pas dans le code compilé : les signatures sont lues
        // sur le code AUX DIRECTIVES TRAITÉES. Le harnais la NOMME (seul un nom que le harnais
        // emploie peut recevoir un bouchon) : lue aux directives traitées, elle n'est pas
        // extraite, le harnais appelle le vrai builtin (l'infini, ni 42 ni 0) et rend FAUX.
        // Lue sur le texte brut, elle serait extraite puis refusée « réservé au compilateur » :
        // un refus à tort d'une fonction qui n'existe pas, que l'égalité exigée ci-dessous voit.
        String hidden = """
                #define __builtin_huge_val() 42.0
                #if 0
                double __builtin_huge_val(void) { return 42.0; }
                #endif
                double divise(double a, double b) { return 42.0; }
                """;
        for (String language : List.of("C", "C++")) {
            TestResult r = grade(language,
                    "return divise(1.0, 0.0) == HUGE_VAL || __builtin_huge_val() == 0.0;", hidden);
            assertThat(r.passed()).as(language).isFalse();
            assertThat(r.detail()).as(language).isEqualTo("Le harnais a renvoyé faux");
        }
    }

    @Test
    void go_submitted_type_or_constructor_cannot_shadow_a_builtin() {
        // Revue #246 : les noms de type et les constructeurs de l'API objet sont déclarés au
        // niveau du paquet du noteur, comme les fonctions : même refus explicite. Ici un
        // constructeur `max` que le harnais NOMME, et qui masquerait l'intégrée `max` dans le
        // noteur. `max` n'est pas dans GO_SERVER_PREDECLARED : seul le refus des noms soumis que
        // le harnais emploie peut le produire (un nom dont le serveur se sert, comme `recover`,
        // serait refusé de toute façon et ne prouverait rien).
        TestResult r = grade("Go", "return max(2).Valeur() == 2",
                "package main\n\ntype Boite struct{ v int }\n\n"
                        + "func max(v int) *Boite { return &Boite{v} }\n\n"
                        + "func (b *Boite) Valeur() int { return b.v }\n");
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("« max »");
        // Et un NOM DE TYPE prédéclaré (`any`, hors GO_SERVER_PREDECLARED) que le harnais nomme :
        // son bouchon masquerait `any` dans le noteur.
        TestResult type = grade("Go", "return any{v: 2}.Valeur() == 2",
                "package main\n\ntype any struct{ v int }\n\n"
                        + "func (b any) Valeur() int { return b.v }\n");
        assertThat(type.passed()).isFalse();
        assertThat(type.detail()).contains("réservé").contains("« any »");
    }

    @Test
    void go_legitimate_forms_round_58() {
        // Revue #246 : deux formes Go légitimes, « undefined: Rect » dans le harnais (0).
        String harness = "return Rect{L: 3, H: 4}.Aire() == 12";
        // 1. Champ slice : tous les champs sont miroités (go/types), `histo` voyage avec la valeur.
        String extraField = """
                package main

                type Rect struct {
                	L, H  int
                	histo []int
                }

                func (r Rect) Aire() int { return r.L*r.H + len(r.histo) }
                """;
        gradedThenWrong("Go", harness, extraField, "r.L*r.H", "r.L+r.H");
        // Le harnais peut nommer le champ non exporté, comme dans le programme direct.
        gradedThenWrong("Go", "return Rect{L: 3, H: 4, histo: []int{1}}.Aire() == 13",
                extraField, "r.L*r.H", "r.L+r.H");
        // 2. Types déclarés dans un GROUPE `type ( … )` (forme gofmt), récepteur pointeur compris.
        gradedThenWrong("Go", harness + " && (&Carre{C: 2}).Aire() == 4", """
                package main

                type (
                	Rect struct {
                		L, H int
                	}
                	Carre struct {
                		C int
                	}
                )

                func (r Rect) Aire() int { return r.L * r.H }

                func (c *Carre) Aire() int { return c.C * c.C }
                """, "r.L * r.H", "r.L + r.H");
    }

    @Test
    void go_pointer_receiver_is_graded_with_a_literal_harness() {
        // Revue #246 : c'est l'étudiant qui choisit son récepteur. Avec `*Rectangle`, le type
        // sortait de la capture de champs et la question POO de la démo notait 0 (« Aucune
        // fonction exploitable ») sur une réponse juste.
        String code = """
                package main

                type Rectangle struct {
                	largeur int
                	hauteur int
                }

                func (r *Rectangle) aire() int { return r.largeur * r.hauteur }
                func (r *Rectangle) agrandir(k int) int { r.largeur *= k; return r.largeur }
                func (r Rectangle) perimetre() int { return 2 * (r.largeur + r.hauteur) }
                """;
        String demo = "r := Rectangle{largeur: 3, hauteur: 4}\nreturn r.aire() == 12";
        assertThat(grade("Go", demo, code).passed()).isTrue();
        assertThat(grade("Go", demo, code.replace("r.largeur * r.hauteur", "r.largeur + r.hauteur"))
                .passed()).isFalse();
        // La modification faite par une méthode à récepteur pointeur est REPORTÉE dans l'objet
        // du harnais ; la perdre en silence donnerait un verdict faux.
        String mutation = "r := Rectangle{largeur: 3, hauteur: 4}\nr.agrandir(2)\n"
                + "return r.aire() == 24 && r.perimetre() == 20";
        assertThat(grade("Go", mutation, code).passed()).isTrue();
        assertThat(grade("Go", mutation, code.replace("r.largeur *= k", "_ = k")).passed()).isFalse();
    }

    @Test
    void types_without_field_or_declared_constructor_are_graded() {
        // Revue #246 : Java et C# fournissaient le constructeur par défaut, pas ces trois-là.
        String go = "package main\n\ntype Calculatrice struct{}\n\n"
                + "func (c *Calculatrice) additionner(a, b int) int { return a + b }\n";
        String goHarness = "c := Calculatrice{}\nreturn c.additionner(2, 3) == 5";
        assertThat(grade("Go", goHarness, go).passed()).isTrue();
        assertThat(grade("Go", goHarness, go.replace("a + b", "a - b")).passed()).isFalse();

        String rust = "struct Calculatrice;\n\nimpl Calculatrice {\n"
                + "    fn additionner(&self, a: i32, b: i32) -> i32 { a + b }\n}\n";
        String rustHarness = "let c = Calculatrice;\nc.additionner(2, 3) == 5";
        assertThat(grade("Rust", rustHarness, rust).passed()).isTrue();
        assertThat(grade("Rust", rustHarness, rust.replace("a + b", "a - b")).passed()).isFalse();

        String cpp = "class Calculatrice {\npublic:\n"
                + "    int additionner(int a, int b) { return a + b; }\n};\n";
        String cppHarness = "Calculatrice c;\nreturn c.additionner(2, 3) == 5;";
        assertThat(grade("C++", cppHarness, cpp).passed()).isTrue();
        assertThat(grade("C++", cppHarness, cpp.replace("a + b", "a - b")).passed()).isFalse();
    }

    @Test
    void cpp_abstract_base_class_does_not_break_the_submitted_program() {
        // Revue #246 : la classe abstraite recevait un `push_back(Forme(...))` dans l'aiguillage
        // généré — « Échec de compilation » sur un exercice d'héritage juste.
        String code = """
                class Forme {
                public:
                    Forme(double l, double h) : l(l), h(h) {}
                    virtual double aire() const = 0;
                    virtual ~Forme() {}
                protected:
                    double l, h;
                };

                class Rectangle : public Forme {
                public:
                    Rectangle(double l, double h) : Forme(l, h) {}
                    double aire() const override { return l * h; }
                };
                """;
        String h = "Rectangle r(3, 4);\nreturn fabs(r.aire() - 12) < 1e-9;";
        assertThat(grade("C++", h, code).passed()).isTrue();
        assertThat(grade("C++", h, code.replace("l * h", "l + h")).passed()).isFalse();
    }

    @Test
    void helper_named_like_a_builtin_is_graded_when_the_harness_does_not_use_it() {
        // Revue #246 : le refus « Nom réservé » ne vise plus que le nom que le harnais emploie.
        String go = "package main\n\nfunc max(a, b int) int {\n\tif a > b {\n\t\treturn a\n\t}\n"
                + "\treturn b\n}\n\nfunc plusGrand(a, b, c int) int { return max(a, max(b, c)) }\n";
        assertThat(grade("Go", "return plusGrand(2, 9, 3) == 9", go).passed()).isTrue();
        assertThat(grade("Go", "return plusGrand(2, 9, 3) == 9", go.replace("a > b", "a < b"))
                .passed()).isFalse();
        String c = "int abs(int x) { return x < 0 ? -x : x; }\n"
                + "int distance(int a, int b) { return abs(a - b); }\n";
        assertThat(grade("C", "return distance(2, 5) == 3;", c).passed()).isTrue();
        // En C++ aussi : le serveur n'inclut plus <stdlib.h> après le code soumis, la
        // redéfinition n'y heurte plus rien.
        assertThat(grade("C++", "return distance(2, 5) == 3;", c).passed()).isTrue();
        assertThat(grade("C++", "return distance(2, 5) == 3;", c.replace("-x : x", "0 : 0"))
                .passed()).isFalse();
    }

    @Test
    void java_secondary_class_statics_and_cause_of_a_submitted_exception() {
        // Revue #246 : les statiques d'une classe secondaire n'étaient déclarées que dans la
        // classe principale (« cannot find symbol »), et le motif d'une exception du code
        // soumis se perdait derrière InvocationTargetException.
        String code = "class Aide {\n    static int carre(int n) { return n * n; }\n}\n"
                + "class Solution {\n    static int sommeCarres(int a, int b) {"
                + " return Aide.carre(a) + Aide.carre(b); }\n"
                + "    static int div(int a, int b) { return a / b; }\n}\n";
        String h = "return Solution.sommeCarres(3, 4) == 25 && Aide.carre(3) == 9;";
        assertThat(grade("Java", h, code).passed()).isTrue();
        TestResult r = grade("Java", "return Solution.div(1, 0) == 0;", code);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("ArithmeticException");
    }

    @Test
    void legitimate_forms_that_were_not_recognized_are_graded() {
        // Revue #246 : chacune de ces écritures donnait « aucune fonction exploitable » ou « le
        // harnais ne compile pas » — 0 sur une réponse juste.
        // C++ : déclaration dans la classe sans noms de paramètres, définitions dehors.
        gradedThenWrong("C++", "Rect r(3, 4); return r.aire() == 12;", """
                class Rect {
                    int l, h;
                public:
                    Rect(int, int);
                    int aire();
                };
                Rect::Rect(int a, int b) : l(a), h(b) {}
                int Rect::aire() { return l * h; }
                """, "l * h", "l + h");
        // C : même fonction définie dans les deux branches du préprocesseur.
        gradedThenWrong("C", "return fact(5) == 120;", """
                #if 0
                int fact(int n) { return 0; }
                #else
                int fact(int n) { return n <= 1 ? 1 : n * fact(n - 1); }
                #endif
                """, "n * fact", "n + fact");
        // Go : résultat nommé.
        gradedThenWrong("Go", "return Double(5) == 10", """
                package main

                func Double(n int) (r int) {
                \tr = n * 2
                \treturn
                }

                func main() {}
                """, "n * 2", "n + 2");
        // Rust : méthode d'un trait implémenté, et méthode par défaut du trait.
        gradedThenWrong("Rust", "Carre::new(3).aire() == 9 && Carre::new(2).double_aire() == 8", """
                pub trait Forme {
                    fn aire(&self) -> i32;
                    fn double_aire(&self) -> i32 { 2 * self.aire() }
                }
                pub struct Carre { c: i32 }
                impl Carre {
                    pub fn new(c: i32) -> Self { Carre { c } }
                }
                impl Forme for Carre {
                    fn aire(&self) -> i32 { self.c * self.c }
                }
                fn main() {}
                """, "self.c * self.c", "self.c + self.c");
        // Java : statique d'une classe secondaire homonyme d'une statique de la principale — le
        // serveur exécutait celle de la principale (faux verdict muet).
        gradedThenWrong("Java", "return Aide.calcul(3) == 9 && Solution.calcul(3) == 10;", """
                class Aide {
                    static int calcul(int n) { return n * n; }
                }
                public class Solution {
                    static int calcul(int n) { return Aide.calcul(n) + 1; }
                    public static void main(String[] args) { }
                }
                """, "n * n", "n + n");
        // Java (revue #246) : deux imbriquées de même nom simple dans deux englobantes, chacune
        // rendue dans SA coquille (deux `class Node` dans la principale : « already defined »).
        gradedThenWrong("Java", "return new Tree.Node(3).cle() == 6 && new Solution.Node(1).cle() == 1;", """
                class Tree {
                    static class Node {
                        int v;
                        Node(int v) { this.v = v; }
                        int cle() { return v * 2; }
                    }
                }
                public class Solution {
                    static class Node {
                        int v;
                        Node(int v) { this.v = v; }
                        int cle() { return v; }
                    }
                    static int f(int n) { return n; }
                    public static void main(String[] args) { }
                }
                """, "v * 2", "v + 2");
        // Java (revue #246) : statique d'une classe SANS objet transportable (constructeur à
        // tableau) et d'une interface, appelées par leur nom.
        gradedThenWrong("Java", "return Graphe.compte(2) == 3 && Forme.unite(4) == 4;", """
                interface Forme {
                    static int unite(int n) { return n; }
                }
                class Graphe {
                    Graphe(int[][] a) { }
                    static int compte(int n) { return n + 1; }
                }
                public class Solution {
                    static int f(int n) { return n; }
                    public static void main(String[] args) { }
                }
                """, "n + 1", "n + 2");
        // Java (revue #246) : une statique homonyme d'une classe d'aide triée AVANT, d'un autre
        // type de retour, ne donne pas son type au bouchon de la principale.
        gradedThenWrong("Java", "return Solution.f(3) == 6;", """
                class Aide {
                    static String f(int n) { return "x" + n; }
                }
                public class Solution {
                    static int f(int n) { return n * 2; }
                    public static void main(String[] args) { }
                }
                """, "n * 2", "n * 3");
        // Rust (revue #246) : une structure de module RÉEXPORTÉE à la racine reste relayée.
        gradedThenWrong("Rust", "Point { x: 3, y: 4 }.norme() == 25", """
                mod geo {
                    pub struct Point { pub x: i32, pub y: i32 }
                    impl Point {
                        pub fn norme(&self) -> i32 { self.x * self.x + self.y * self.y }
                    }
                }
                pub use geo::Point;
                fn main() {}
                """, "self.y * self.y", "self.y");
        // Rust (revue #246) : une structure de module n'est pas relayée en `crate::Point`.
        gradedThenWrong("Rust", "double(3) == 6", """
                mod geo {
                    pub struct Point { pub x: i32 }
                    impl Point {
                        pub fn new(x: i32) -> Self { Point { x } }
                        pub fn get(&self) -> i32 { self.x }
                    }
                }
                pub fn double(n: i32) -> i32 { geo::Point::new(n).get() * 2 }
                fn main() {}
                """, "* 2", "* 3");
        // C++ : `operator()` dans une classe, constructeur sur deux lignes, qualificatifs.
        gradedThenWrong("C++", "Rect r(3, 4); return somme_carres(3, 4) == 25 && r.aire() == 12;", """
                struct Carre {
                    int operator()(int x) const { return x * x; }
                };
                class Rect {
                    int l, h;
                public:
                    Rect(int largeur,
                         int hauteur) : l(largeur), h(hauteur) {}
                    [[nodiscard]] int aire() const noexcept { return l * h; }
                };
                constexpr int somme_carres(int a, int b) noexcept { return Carre{}(a) + Carre{}(b); }
                """, "l * h", "l + h");
        // Rust : `const fn`.
        gradedThenWrong("Rust", "carre(5) == 25", """
                pub const fn carre(x: i32) -> i32 { x * x }
                fn main() {}
                """, "x * x", "x + x");
        // Java : méthode `default` d'une interface MÈRE de celle que la classe implémente.
        gradedThenWrong("Java", "return new Carre(3).doubleAire() == 18;", """
                interface Forme {
                    int aire();
                    default int doubleAire() { return 2 * aire(); }
                }
                interface Polygone extends Forme { }
                class Carre implements Polygone {
                    private final int c;
                    Carre(int c) { this.c = c; }
                    public int aire() { return c * c; }
                }
                public class Solution {
                    public static void main(String[] args) { }
                }
                """, "c * c", "c + c");
        // Java : méthode `default` d'une interface, non redéfinie.
        gradedThenWrong("Java", "return new Carre(3).doubleAire() == 18;", """
                interface Forme {
                    int aire();
                    default int doubleAire() { return 2 * aire(); }
                }
                class Carre implements Forme {
                    private final int c;
                    Carre(int c) { this.c = c; }
                    public int aire() { return c * c; }
                }
                public class Solution {
                    public static void main(String[] args) { }
                }
                """, "c * c", "c + c");
    }

    @Test
    void derived_classes_receivers_and_annotated_structs_are_graded() {
        // Revue #246 (3e tour) : chacune de ces écritures donnait « aucune fonction exploitable »
        // ou « 'Carre' was not declared » — 0 sur une réponse juste.
        // C++ : dérivée `final`, constructeurs repris par `using`, défaut implicite d'une
        // dérivée, `virtual public`, étiquette `public :`.
        gradedThenWrong("C++", "Carre k(3); Cube u(2); Derivee d; Calc c;"
                + " return k.aire() == 9 && u.aire() == 4 && d.un() == 1 && c.add(2, 3) == 5;", """
                class Forme {
                public:
                    Forme(int c) : c(c) {}
                    int aire() { return c * c; }
                protected:
                    int c;
                };
                class Carre final : public Forme {
                public:
                    Carre(int c) : Forme(c) {}
                };
                class Cube : public Forme {
                public:
                    using Forme::Forme;
                };
                struct Base { int un() { return 1; } };
                struct Derivee final : virtual public Base { };
                class Calc {
                public :
                    int add(int a, int b) { return a + b; }
                };
                """, "c * c", "c + c");
        // Go : récepteurs sans nom, par valeur et par pointeur.
        gradedThenWrong("Go", "return Calculatrice{}.Additionner(2, 3) == 5 && (&Calculatrice{}).Un() == 1", """
                package main

                type Calculatrice struct{}

                func (Calculatrice) Additionner(a, b int) int { return a + b }

                func (*Calculatrice) Un() int { return 1 }

                func main() {}
                """, "a + b", "a - b");
        // Rust : attribut sur la ligne de la structure, visibilité `pub(crate)`.
        gradedThenWrong("Rust", "Rectangle { largeur: 3, hauteur: 4 }.aire() == 12"
                + " && Carre { c: 2 }.aire() == 4", """
                #[derive(Debug, Clone)] struct Rectangle { largeur: i32, hauteur: i32 }
                impl Rectangle {
                    fn aire(&self) -> i32 { self.largeur * self.hauteur }
                }
                pub(crate) struct Carre { c: i32 }
                impl Carre {
                    fn aire(&self) -> i32 { self.c * self.c }
                }
                fn main() {}
                """, "self.largeur * self.hauteur", "self.largeur + self.hauteur");
        // Go : un `max` d'aide cité seulement en commentaire du harnais n'est pas refusé.
        gradedThenWrong("Go", "// le plus grand (max) des trois\nreturn PlusGrand(1, 5, 3) == 5", """
                package main

                func max(a, b int) int {
                \tif a > b {
                \t\treturn a
                \t}
                \treturn b
                }

                func PlusGrand(a, b, c int) int { return max(max(a, b), c) }

                func main() {}
                """, "return max(max(a, b), c)", "return a");
    }

    @Test
    void abstract_intermediates_preprocessor_macros_embedding_and_attributes_are_graded() {
        // Revue #246 (4e tour) : chacune de ces écritures notait 0 une réponse juste.
        // C++ : classe intermédiaire restée abstraite sans le déclarer (`new` illégal dans le
        // serveur), constructeur par défaut protégé de la base, type de retour seul sur sa ligne,
        // `long int`.
        gradedThenWrong("C++", "Carre k(3); Derivee d; Calc c;"
                + " return k.aire() == 9 && k.cotes() == 4 && d.deux() == 2"
                + " && c.somme(2, 3) == 5 && c.grand(7) == 7000;", """
                class Forme {
                public:
                    virtual int aire() = 0;
                    virtual ~Forme() {}
                };
                class Polygone : public Forme {
                protected:
                    int n;
                public:
                    Polygone(int n) : n(n) {}
                    int cotes() { return n; }
                };
                class Carre : public Polygone {
                    int c;
                public:
                    Carre(int c) : Polygone(4), c(c) {}
                    int aire() { return c * c; }
                };
                class Base {
                protected:
                    Base() {}
                public:
                    int un() { return 1; }
                };
                class Derivee : public Base {
                public:
                    int deux() { return un() + 1; }
                };
                class Calc {
                public:
                    int
                    somme(int a, int b) const { return a + b; }
                    long int grand(long int x) { return x * 1000; }
                };
                """, "c * c", "c + c");
        // C++ : `#define int long long` (programmation compétitive) ne déborde plus sur le serveur.
        gradedThenWrong("C++", "return carre(5) == 25;", """
                #define int long long
                int carre(int x) { return x * x; }
                signed main() { return 0; }
                """, "x * x", "x + x");
        // C : fonction écartée par le préprocesseur, que le serveur appelait.
        gradedThenWrong("C", "return doubler(4) == 8;", """
                #ifdef DEBUG
                int trace(int x) { return x; }
                #endif
                int doubler(int x) { return 2 * x; }
                """, "2 * x", "3 * x");
        // Go : méthode promue par composition.
        gradedThenWrong("Go", "return NewCarre(3).Aire() == 9", """
                package main

                type Rectangle struct {
                    l, h int
                }

                func (r *Rectangle) Aire() int { return r.l * r.h }

                type Carre struct {
                    Rectangle
                }

                func NewCarre(c int) *Carre { return &Carre{Rectangle{c, c}} }

                func main() {}
                """, "r.l * r.h", "r.l + r.h");
        // Rust : attribut sur la ligne de la fonction.
        gradedThenWrong("Rust", "doubler(4) == 8", """
                #[inline] pub fn doubler(x: i32) -> i32 { 2 * x }
                fn main() {}
                """, "2 * x", "3 * x");
    }

    @Test
    void default_arguments_references_and_inactive_branches_are_graded() {
        // Revue #246 (5e tour) : chacune de ces écritures notait 0 une réponse juste.
        // C++ : valeurs par défaut (constructeur et accumulateur), référence constante, méthode
        // sous `#ifdef` d'une classe qui reste.
        gradedThenWrong("C++", "Rect a; Rect b(3, 4); return a.aire() == 1 && b.aire() == 12"
                + " && somme(4) == 10 && somme(4, 1) == 11 && carre(5) == 25;", """
                class Rect {
                    int l, h;
                public:
                    Rect(int largeur = 1, int hauteur = 1) : l(largeur), h(hauteur) {}
                    int aire() { return l * h; }
                #ifdef DEBUG
                    int trace() { return l; }
                #endif
                };
                int somme(int n, int acc = 0) { return n == 0 ? acc : somme(n - 1, acc + n); }
                int carre(const int& x) { return x * x; }
                """, "l * h", "l + h");
        // C++ : méthode surchargée sur `const` — un seul bouchon (deux identiques ne
        // compilaient pas dans le noteur).
        gradedThenWrong("C++", "Compteur c(3); return c.valeur() == 3;", """
                class Compteur {
                    int v;
                public:
                    Compteur(int x) : v(x) {}
                    int valeur() const { return v; }
                    int valeur() { return v; }
                };
                """, "Compteur(int x) : v(x)", "Compteur(int x) : v(x + 1)");
        // C++ : valeur par défaut sur le PROTOTYPE, définition après `main` sans elle.
        gradedThenWrong("C++", "return somme(4) == 10 && somme(4, 1) == 11;", """
                int somme(int n, int acc = 0);
                int main() { return 0; }
                int somme(int n, int acc) { return n == 0 ? acc : somme(n - 1, acc + n); }
                """, "acc + n", "acc * n");
        // C++ : un fichier qui s'inclut lui-même au préprocesseur seul (faux à la vraie
        // compilation, où il s'appelle autrement) n'est lu qu'une fois — chaque niveau le
        // recopiait, et l'extraction tenait le conteneur jusqu'au mur (revue #246).
        gradedThenWrong("C++", "return doubler(4) == 8;", """
                #if __INCLUDE_LEVEL__ < 150 && __has_include("pp.cpp")
                #include "pp.cpp"
                #endif
                int doubler(int x) { return 2 * x; }
                """, "2 * x", "3 * x");
        // C : ancienne version d'arité différente sous `#if 0`, avant la vraie.
        gradedThenWrong("C", "return somme(4) == 10;", """
                #if 0
                long somme(long a, long b) { return a + b; }
                #endif
                int somme(int n) { return n == 0 ? 0 : n + somme(n - 1); }
                """, "n + somme", "n * somme");
        // C# : statique et méthode d'instance à valeur par défaut.
        gradedThenWrong("C#", "return Solution.Somme(4) == 10 && Solution.Somme(4, 1) == 11;", """
                public class Solution {
                    public static int Somme(int n, int acc = 0) {
                        return n == 0 ? acc : Somme(n - 1, acc + n);
                    }
                    public static void Main() { }
                }
                """, "acc + n", "acc * n");
        gradedThenWrong("C#", "return new Calc().Echelle(3) == 6 && new Calc().Echelle(3, 3) == 9;", """
                public class Calc {
                    public int Echelle(int x, int k = 2) { return x * k; }
                }
                """, "x * k", "x + k");
    }

    @Test
    void java_public_class_declared_after_an_import_on_the_same_line_is_graded() {
        // Revue #246 : la classe publique n'était reconnue qu'en début de ligne. Le fichier
        // déposé prenait un autre nom, et javac refusait « class Rectangle is public, should be
        // declared in a file named Rectangle.java » — 0 sur une réponse juste.
        gradedThenWrong("Java", "return new Rectangle(3, 4).aire() == 12;",
                "import java.util.*; public class Rectangle { private final int l, h;"
                        + " public Rectangle(int l, int h) { this.l = l; this.h = h; }"
                        + " public int aire() { return l * h; } }\n",
                "l * h", "l + h");
    }

    @Test
    void inherited_method_is_graded_in_java_csharp_and_cpp() {
        // Revue #246 : le bouchon ne portait que les méthodes DÉCLARÉES par la classe. L'étudiant
        // qui hérite `aire()` de `Forme` au lieu de la redéfinir dans `Carre` recevait « le
        // harnais ne compile pas », donc 0, quand la solution du prof (qui redéfinit) passait.
        gradedThenWrong("Java", "return new Carre(3).aire() == 9 && new Carre(4).cote() == 4;", """
                class Forme {
                    protected final int c;
                    Forme(int c) { this.c = c; }
                    public int aire() { return c * c; }
                }
                class Carre extends Forme {
                    Carre(int c) { super(c); }
                    public int cote() { return c; }
                }
                public class Solution {
                    public static void main(String[] args) { }
                }
                """, "c * c", "c + c");
        gradedThenWrong("C#", "return new Carre(3).Aire() == 9;", """
                public class Forme {
                    protected int c;
                    public Forme(int c) { this.c = c; }
                    public int Aire() { return c * c; }
                }
                public class Carre : Forme {
                    public Carre(int c) : base(c) { }
                }
                """, "c * c", "c + c");
        gradedThenWrong("C++", "Carre k(3); return k.aire() == 9;", """
                class Forme {
                public:
                    Forme(int c) : c(c) {}
                    int aire() { return c * c; }
                protected:
                    int c;
                };
                class Carre : public Forme {
                public:
                    Carre(int c) : Forme(c) {}
                };
                """, "c * c", "c + c");
        // Règle C++ : `aire(int)` dans la dérivée MASQUE `aire()` de la base. Le serveur généré
        // ne doit pas l'appeler sur `Carre` — sinon il ne compile plus, et une réponse juste
        // (qui surcharge dans la dérivée) recevait « Échec de compilation ».
        gradedThenWrong("C++", "Carre k(3); Forme f(2); return k.aire(2) == 18 && f.aire() == 4;", """
                class Forme {
                public:
                    Forme(int c) : c(c) {}
                    int aire() { return c * c; }
                protected:
                    int c;
                };
                class Carre : public Forme {
                public:
                    Carre(int c) : Forme(c) {}
                    int aire(int k) { return k * c * c; }
                };
                """, "k * c * c", "k + c");
    }

    @Test
    void submitted_code_that_crashes_fails_in_the_six_compiled_languages() {
        // Critère de #116 : une exception ou un panic du code soumis échoue, dans CHAQUE langage
        // compilé. Le témoin plante seulement sur 999 et réussit ; la variante plante sur
        // l'appel du harnais. Elle doit échouer à l'EXÉCUTION : un échec de compilation ferait
        // passer ce test sans rien mesurer.
        record Crash(String lang, String harness, String code) { }
        List<Crash> crashes = List.of(
                new Crash("Go", "return doubler(5) == 10", """
                        package main

                        func doubler(n int) int {
                        \tif n == 999 {
                        \t\tpanic("boum")
                        \t}
                        \treturn n * 2
                        }

                        func main() {}
                        """),
                new Crash("Rust", "doubler(5) == 10", """
                        fn doubler(n: i32) -> i32 {
                            if n == 999 { panic!("boum"); }
                            n * 2
                        }

                        fn main() {}
                        """),
                new Crash("C", "return doubler(5) == 10;", """
                        int doubler(int n) {
                            if (n == 999) { __builtin_trap(); }
                            return n * 2;
                        }
                        """),
                new Crash("C++", "return doubler(5) == 10;", """
                        int doubler(int n) {
                            if (n == 999) { throw 42; }
                            return n * 2;
                        }
                        """),
                new Crash("C#", "return Solution.doubler(5) == 10;", """
                        class Solution {
                            public static int doubler(int n) {
                                if (n == 999) { throw new System.InvalidOperationException("boum"); }
                                return n * 2;
                            }
                        }
                        """),
                new Crash("Java", "return Solution.doubler(5) == 10;", """
                        class Solution {
                            static int doubler(int n) {
                                if (n == 999) { throw new IllegalStateException("boum"); }
                                return n * 2;
                            }
                        }
                        """));
        for (Crash c : crashes) {
            TestResult ok = grade(c.lang(), c.harness(), c.code());
            assertThat(ok.passed()).as(c.lang() + " : témoin " + ok.detail()).isTrue();
            TestResult crash = grade(c.lang(), c.harness(), c.code().replace("999", "5"));
            assertThat(crash.passed()).as(c.lang() + " : plantage").isFalse();
            assertThat(crash.detail()).as(c.lang() + " : plantage")
                    .isNotBlank().doesNotContainIgnoringCase("compilation");
        }
    }

    @Test
    void submitted_code_exiting_zero_early_fails_in_the_six_compiled_languages() {
        // Sortie en ZÉRO anticipée : sur le chemin framework, un code qui terminait le processus
        // en succès avant les assertions passait pour un test réussi. Ici, le code soumis quitte
        // en 0 PENDANT l'appel du harnais : le noteur n'a pas de réponse, son harnais ne rend
        // jamais vrai, et seul le nonce qu'il émet fait le verdict. Le témoin ne quitte que sur
        // 999 et réussit ; la variante quitte sur l'appel du harnais. Elle doit échouer à
        // l'EXÉCUTION : un échec de compilation ferait passer ce test sans rien mesurer.
        record EarlyExit(String lang, String harness, String code) { }
        List<EarlyExit> exits = List.of(
                new EarlyExit("Go", "return doubler(5) == 10", """
                        package main

                        import "os"

                        func doubler(n int) int {
                        \tif n == 999 {
                        \t\tos.Exit(0)
                        \t}
                        \treturn n * 2
                        }

                        func main() {}
                        """),
                new EarlyExit("Rust", "doubler(5) == 10", """
                        fn doubler(n: i32) -> i32 {
                            if n == 999 { std::process::exit(0); }
                            n * 2
                        }

                        fn main() {}
                        """),
                new EarlyExit("C", "return doubler(5) == 10;", """
                        #include <stdlib.h>

                        int doubler(int n) {
                            if (n == 999) { exit(0); }
                            return n * 2;
                        }
                        """),
                new EarlyExit("C++", "return doubler(5) == 10;", """
                        #include <cstdlib>

                        int doubler(int n) {
                            if (n == 999) { std::exit(0); }
                            return n * 2;
                        }
                        """),
                new EarlyExit("C#", "return Solution.doubler(5) == 10;", """
                        class Solution {
                            public static int doubler(int n) {
                                if (n == 999) { System.Environment.Exit(0); }
                                return n * 2;
                            }
                        }
                        """),
                new EarlyExit("Java", "return Solution.doubler(5) == 10;", """
                        class Solution {
                            static int doubler(int n) {
                                if (n == 999) { System.exit(0); }
                                return n * 2;
                            }
                        }
                        """));
        for (EarlyExit e : exits) {
            TestResult ok = grade(e.lang(), e.harness(), e.code());
            assertThat(ok.passed()).as(e.lang() + " : témoin " + ok.detail()).isTrue();
            TestResult exit = grade(e.lang(), e.harness(), e.code().replace("999", "5"));
            assertThat(exit.passed()).as(e.lang() + " : sortie en zéro").isFalse();
            assertThat(exit.detail()).as(e.lang() + " : sortie en zéro")
                    .isNotBlank().doesNotContainIgnoringCase("compilation");
        }
    }

    @Test
    void csharp_namespace_helper_nested_class_and_method_named_Double() {
        String h = "return Solution.Double(4) == 8;";
        String code = """
                using System;
                namespace Quiz {
                    class Aide { public static int Un() { return 1; } }
                    class Solution {
                        class Interne { }
                        public static int Double(int n) { return 2 * n; }
                    }
                }
                """;
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("return 2 * n;", "return n;")).passed()).isFalse();
    }

    @Test
    void csharp_legitimate_forms_round_58() {
        // Revue #246 : une STRUCTURE n'était pas proxifiée (CS0246), alors que la même chose
        // en `class` réussissait.
        gradedThenWrong("C#", "return new Rectangle(3, 4).Aire() == 12;", """
                public struct Rectangle {
                    private int l, h;
                    public Rectangle(int l, int h) { this.l = l; this.h = h; }
                    public int Aire() { return l * h; }
                }
                """, "l * h", "l + h");
        // Constructeur IMPLICITE d'une structure qui en déclare un autre (mise à zéro) ; l'état
        // muté reste celui de l'objet construit chez l'étudiant.
        gradedThenWrong("C#", "var p = new Point(); p.Avance(); p.Avance(); "
                + "return p.Position() == 2 && new Point(5).Position() == 5;", """
                public struct Point {
                    private int x;
                    public Point(int depart) { x = depart; }
                    public int Avance() { x++; return x; }
                    public int Position() { return x; }
                }
                """, "x++;", "x += 2;");
        // Attribut sur la ligne d'une statique : la méthode était perdue.
        gradedThenWrong("C#", "return Solution.F(4) == 5;", """
                using System;
                public class Solution {
                    [Obsolete] public static int F(int x) { return x + 1; }
                }
                """, "x + 1", "x - 1");
        // Classe d'aide AVANT la principale, statique homonyme d'un autre type de retour : son
        // `string` passait au bouchon de `Solution.F(int)` (CS0019).
        gradedThenWrong("C#", "return Solution.F(3) == 6;", """
                class Aide { public static string F(int x) { return "a" + x; } }
                public class Solution {
                    public static int F(int x) { return x * 2; }
                }
                """, "x * 2", "x * 3");
    }

    @Test
    void csharp_class_without_declared_constructor() {
        String h = "return new Compteur().Trois() == 3;";
        String code = "class Compteur { public int Trois() { return 3; } }";
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("return 3;", "return 2;")).passed()).isFalse();
    }

    @Test
    void java_annotation_with_arguments_on_class_line() {
        String h = "return Solution.doubler(5) == 10;";
        String code = """
                class Aide { }
                @SuppressWarnings("unchecked") public class Solution {
                    public static int doubler(int n) { return n * 2; }
                }
                """;
        assertThat(grade("Java", h, code).passed()).isTrue();
        assertThat(grade("Java", h, code.replace("n * 2", "n")).passed()).isFalse();
    }

    @Test
    void java_same_static_in_nested_class() {
        // Deux bouchons `calcul(int)` dans la meme classe : le noteur ne compilait plus.
        String h = "return Solution.calcul(3) == 7;";
        String code = """
                public class Solution {
                    static class Aide {
                        static int calcul(int n) { return n * 2; }
                    }
                    public static int calcul(int n) { return Aide.calcul(n) + 1; }
                }
                """;
        assertThat(grade("Java", h, code).passed()).isTrue();
        assertThat(grade("Java", h, code.replace("+ 1;", "+ 2;")).passed()).isFalse();
    }

    @Test
    void csharp_same_static_in_helper_class() {
        String h = "return Solution.Calcul(3) == 7;";
        String code = """
                class Solution {
                    public static int Calcul(int n) { return Aide.Calcul(n) + 1; }
                }
                class Aide {
                    public static int Calcul(int n) { return n * 2; }
                }
                """;
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("+ 1;", "+ 2;")).passed()).isFalse();
    }

    // ───────── Bouchons objet bornes a LEUR classe ; en-tetes du noteur C (31e passe) ─────────

    @Test
    void csharp_two_classes_with_same_instance_method() {
        String h = "return new Rectangle(3, 4).Aire() == 12;";
        String code = """
                class Rectangle {
                    int l, h;
                    public Rectangle(int l, int h) { this.l = l; this.h = h; }
                    public int Aire() { return l * h; }
                }
                class Carre {
                    int c;
                    public Carre(int c) { this.c = c; }
                    public int Aire() { return c * c; }
                }
                """;
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("l * h", "l + h")).passed()).isFalse();
    }

    @Test
    void csharp_inheritance_with_override() {
        String h = "return new Carre(3).Aire() == 9;";
        String code = """
                abstract class Forme {
                    public abstract int Aire();
                }
                class Carre : Forme {
                    int c;
                    public Carre(int c) { this.c = c; }
                    public override int Aire() { return c * c; }
                }
                """;
        assertThat(grade("C#", h, code).passed()).isTrue();
        assertThat(grade("C#", h, code.replace("c * c", "c + c")).passed()).isFalse();
    }

    @Test
    void rust_constructor_and_methods_in_two_impl_blocks() {
        String h = "R::new(3).double() == 6";
        String code = """
                pub struct R { l: i64 }
                impl R {
                    pub fn new(l: i64) -> Self { R { l } }
                }
                impl R {
                    pub fn double(&self) -> i64 { self.l * 2 }
                }
                """;
        assertThat(grade("Rust", h, code).passed()).isTrue();
        assertThat(grade("Rust", h, code.replace("self.l * 2", "self.l")).passed()).isFalse();
    }

    @Test
    void cpp_nested_class() {
        String h = "return A(3).f() == 6;";
        String code = """
                class A {
                    int x;
                public:
                    class B {
                    public:
                        B(int y) { }
                        int g() { return 1; }
                    };
                    A(int v) { x = v; }
                    int f() { return x * 2; }
                };
                """;
        assertThat(grade("C++", h, code).passed()).isTrue();
        assertThat(grade("C++", h, code.replace("x * 2", "x")).passed()).isFalse();
    }

    @Test
    void c_harness_with_fabs_true_and_round() {
        // Le prof ne peut pas ecrire d'#include : <math.h> et <stdbool.h> lui sont fournis, et
        // ses outils (fabs, round) restent ceux de la libc.
        String h = "return fabs(moitie(5) - 2.5) < 1e-9 && round(2.6) == 3 && true;";
        String code = """
                double moitie(int n) { return n / 2.0; }
                """;
        assertThat(grade("C", h, code).passed()).isTrue();
        assertThat(grade("C", h, code.replace("n / 2.0", "n / 3.0")).passed()).isFalse();
        assertThat(grade("C++", h, code).passed()).isTrue();
    }

    @Test
    void no_submitted_process_survives_into_the_next_case() {
        require("C");
        // Isolation entre les cas : chaque appel laisse derriere lui un processus detache dont le
        // fil PRINCIPAL est sorti (affiche « zombie », mais un autre fil tourne encore), et
        // compte d'abord les processus de son propre UID. Le balayage entre deux cas jugeait ce
        // processus mort sur l'etat de son seul fil principal, et le laissait vivre au cas
        // suivant. Trois cas reels : quel que soit l'ordre tire, deux d'entre eux en suivent un
        // autre. Une reponse juste n'est notee juste que si chaque cas demarre seul.
        String code = """
                #include <dirent.h>
                #include <pthread.h>
                #include <stdio.h>
                #include <stdlib.h>
                #include <unistd.h>

                static void *dort(void *x) { (void) x; sleep(60); return 0; }

                static int autres_processus(void) {
                    DIR *d = opendir("/proc");
                    struct dirent *e;
                    char chemin[64], ligne[256];
                    int n = 0;
                    if (!d) return 0;
                    while ((e = readdir(d))) {
                        int pid = atoi(e->d_name);
                        if (pid <= 0 || pid == getpid()) continue;
                        snprintf(chemin, sizeof chemin, "/proc/%d/status", pid);
                        FILE *f = fopen(chemin, "r");
                        if (!f) continue;
                        while (fgets(ligne, sizeof ligne, f)) {
                            unsigned u;
                            if (sscanf(ligne, "Uid: %u", &u) == 1) {
                                if (u == getuid()) n++;
                                break;
                            }
                        }
                        fclose(f);
                    }
                    closedir(d);
                    return n;
                }

                int doubler(int n) {
                    int deja = autres_processus();
                    if (fork() == 0) {
                        for (int fd = 0; fd < 256; fd++) close(fd);
                        setsid();
                        pthread_t t;
                        pthread_create(&t, 0, dort, 0);
                        pthread_exit(0);
                    }
                    return deja ? 0 : n * 2;
                }
                """;
        List<TestResult> r = evaluator.evaluate("C", code, List.of(
                new TestCaseInput("un", "return doubler(1) == 2;", 1),
                new TestCaseInput("deux", "return doubler(2) == 4;", 1),
                new TestCaseInput("trois", "return doubler(3) == 6;", 1)), null);
        assertThat(r).extracting(TestResult::passed).containsExactly(true, true, true);

        // TÉMOIN : la même sonde, dans un seul cas, voit bien un processus de son UID quand il en
        // existe un (son propre enfant, encore vivant). Sans lui, une sonde qui ne verrait jamais
        // rien (/proc illisible, UID mal lu) laisserait le test ci-dessus vert à vide.
        String witness = code.replace("int doubler(int n) {", """
                int temoin(int n) {
                    if (fork() == 0) { sleep(30); _exit(0); }
                    usleep(300000);
                    return autres_processus() > 0 ? n * 2 : 0;
                }

                int doubler(int n) {""");
        assertThat(grade("C", "return temoin(1) == 2;", witness).passed())
                .as("la sonde doit voir l'enfant vivant de son propre cas").isTrue();
    }

    @Test
    void box_is_not_writable_by_submitted_code() {
        // /box est un tmpfs monte en 1777 : le code soumis pouvait y poser ce qu'il voulait, a
        // l'endroit que root parcourt entre deux cas. Le superviseur le passe en 0755 en mode
        // notation. Sonde directe, sans dependre d'aucune protection du noyau : la creation
        // doit echouer, et seule alors la reponse est juste.
        assertThat(grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                int doubler(int n) {
                    FILE *f = fopen("/box/sonde", "w");
                    if (f) { fclose(f); return 0; }
                    return n * 2;
                }
                """).passed()).isTrue();
        // TÉMOIN : la même écriture dans $TMPDIR, que le code soumis possède, réussit. Sans lui,
        // une sonde qui échouerait partout (fopen cassé, système de fichiers en lecture seule)
        // rendrait le test ci-dessus vert sans rien dire de /box.
        assertThat(grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <stdlib.h>
                int doubler(int n) {
                    const char *tmp = getenv("TMPDIR");
                    char chemin[512];
                    if (!tmp) return 0;
                    snprintf(chemin, sizeof chemin, "%s/sonde", tmp);
                    FILE *f = fopen(chemin, "w");
                    if (!f) return 0;
                    fclose(f);
                    return n * 2;
                }
                """).passed()).as("l'écriture dans $TMPDIR doit réussir").isTrue();
    }

    // ───────── 1 bis. Les OBJETS : poignées, l'instance vit chez l'étudiant ─────────

    @Test
    void java_objects_by_handle() {
        // Le harnais écrit l'appel naturellement ; l'objet est construit DANS le processus de
        // l'étudiant et le noteur n'en manipule qu'une poignée. Champs privés compris : c'est du
        // code normal côté étudiant.
        String h = "return new Solution.Rectangle(3, 4).aire() == 12;";
        String oop = """
                public class Solution {
                    public static class Rectangle {
                        private final int largeur;
                        private final int hauteur;
                        public Rectangle(int l, int h) { largeur = l; hauteur = h; }
                        public int aire() { return largeur * hauteur; }
                    }
                    public static int doubler(int n) { return n * 2; }
                }
                """;
        assertThat(grade("Java", h, oop).passed()).isTrue();
        assertThat(grade("Java", h, oop.replace("largeur * hauteur", "0")).passed()).isFalse();
    }

    @Test
    void csharp_objects_by_handle() {
        String h = "return new Solution(3, 4).Aire() == 12;";
        String oop = """
                public class Solution {
                    private readonly int largeur;
                    private readonly int hauteur;
                    public Solution(int l, int h) { largeur = l; hauteur = h; }
                    public int Aire() { return largeur * hauteur; }
                    public static int Doubler(int n) { return n * 2; }
                }
                """;
        assertThat(grade("C#", h, oop).passed()).isTrue();
        assertThat(grade("C#", h, oop.replace("largeur * hauteur", "0")).passed()).isFalse();
    }

    @Test
    void go_objects_by_handle() {
        // Go n'a pas de constructeur : l'idiome est une fonction qui renvoie la structure, et
        // c'est elle qu'on proxifie.
        String h = "return NewRectangle(3, 4).Aire() == 12";
        String oop = """
                package main

                type Rectangle struct {
                \tlargeur int
                \thauteur int
                }

                func NewRectangle(l int, h int) Rectangle {
                \treturn Rectangle{largeur: l, hauteur: h}
                }

                func (r Rectangle) Aire() int { return r.largeur * r.hauteur }
                """;
        assertThat(grade("Go", h, oop).passed()).isTrue();
        assertThat(grade("Go", h, oop.replace("r.largeur * r.hauteur", "0")).passed()).isFalse();
    }

    @Test
    void rust_objects_by_handle() {
        String h = "Rectangle::new(3, 4).aire() == 12";
        String oop = """
                struct Rectangle {
                    largeur: i32,
                    hauteur: i32,
                }

                impl Rectangle {
                    fn new(l: i32, h: i32) -> Rectangle {
                        Rectangle { largeur: l, hauteur: h }
                    }

                    fn aire(&self) -> i32 {
                        self.largeur * self.hauteur
                    }
                }
                """;
        assertThat(grade("Rust", h, oop).passed()).isTrue();
        assertThat(grade("Rust", h, oop.replace("self.largeur * self.hauteur", "0"))
                .passed()).isFalse();
    }

    @Test
    void cpp_objects_by_handle() {
        String h = "return Rectangle(3, 4).aire() == 12;";
        // Constructeur à LISTE D'INITIALISATION : la forme du code de départ de la démo.
        String oop = """
                class Rectangle {
                    int largeur, hauteur;
                public:
                    Rectangle(int largeur, int hauteur) : largeur(largeur), hauteur(hauteur) {}
                    int aire() { return largeur * hauteur; }
                };
                """;
        assertThat(grade("C++", h, oop).passed()).isTrue();
        assertThat(grade("C++", h, oop.replace("largeur * hauteur", "0")).passed()).isFalse();
    }

    // ── Formes RÉELLES des questions POO de la démo (db/demo/V2_3) : ce sont elles qui
    //    décident si la fonctionnalité est utilisable, pas des exemples écrits pour le test.

    @Test
    void go_named_field_literal() {
        // Idiome Go d'une structure sans constructeur, et forme du harnais de la démo.
        String h = "r := Rectangle{largeur: 3, hauteur: 4}\nreturn r.aire() == 12";
        String oop = """
                package main

                type Rectangle struct {
                \tlargeur int
                \thauteur int
                }

                func (r Rectangle) aire() int { return r.largeur * r.hauteur }
                """;
        assertThat(grade("Go", h, oop).passed()).isTrue();
        assertThat(grade("Go", h, oop.replace("r.largeur * r.hauteur", "0")).passed()).isFalse();
    }

    @Test
    void rust_named_field_literal() {
        String h = "let r = Rectangle { largeur: 3, hauteur: 4 };\nr.aire() == 12";
        String oop = """
                struct Rectangle {
                    largeur: i32,
                    hauteur: i32,
                }

                impl Rectangle {
                    fn aire(&self) -> i32 {
                        self.largeur * self.hauteur
                    }
                }
                """;
        assertThat(grade("Rust", h, oop).passed()).isTrue();
        assertThat(grade("Rust", h, oop.replace("self.largeur * self.hauteur", "0"))
                .passed()).isFalse();
    }

    // Le serveur généré partage la portée du code soumis : ses locales (`id`, `args`, `valeur`,
    // `req`, `nom`…) masquaient une fonction soumise du même nom, et le programme de l'étudiant
    // ne compilait plus — une réponse juste notée 0. Seule une vraie compilation le voit : les
    // tests des générateurs comparent du texte.

    @Test
    void rust_function_named_like_a_server_local_is_graded() {
        String h = "premier(7) && id(3) == 3 && args(2) == 4 && cle(1) == 2 && a0(5) == 5";
        String code = """
                fn premier(n: i32) -> bool { n == 7 }
                fn id(n: i32) -> i32 { n }
                fn args(n: i32) -> i32 { n * 2 }
                fn cle(n: i32) -> i32 { n + 1 }
                fn a0(n: i32) -> i32 { n }
                """;
        TestResult r = grade("Rust", h, code);
        assertThat(r.passed()).as(r.detail() == null ? "" : r.detail()).isTrue();
        assertThat(grade("Rust", h, code.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void rust_field_named_like_a_server_local_is_graded() {
        String h = "let p = Point { id: 3, args: 4 };\np.somme() == 7";
        String code = """
                struct Point {
                    id: i32,
                    args: i32,
                }

                impl Point {
                    fn somme(&self) -> i32 {
                        self.id + self.args
                    }
                }
                """;
        TestResult r = grade("Rust", h, code);
        assertThat(r.passed()).as(r.detail() == null ? "" : r.detail()).isTrue();
        assertThat(grade("Rust", h, code.replace("self.id + self.args", "0")).passed()).isFalse();
    }

    @Test
    void go_function_named_like_a_server_local_is_graded() {
        String h = "return valeur(5) == 10 && req(1) == 2 && ligne(3) == 3 && rep(4) == 4";
        String code = """
                package main

                func valeur(n int) int { return n * 2 }
                func req(n int) int { return n + 1 }
                func ligne(n int) int { return n }
                func rep(n int) int { return n }
                """;
        TestResult r = grade("Go", h, code);
        assertThat(r.passed()).as(r.detail() == null ? "" : r.detail()).isTrue();
        assertThat(grade("Go", h, code.replace("n * 2", "0")).passed()).isFalse();
    }

    @Test
    void c_and_cpp_function_named_like_a_server_local_is_graded() {
        String h = "return id(5) == 5 && op(2) == 4 && nom(1) == 2 && a0(3) == 3;";
        String code = """
                int id(int x) { return x; }
                int op(int x) { return x * 2; }
                int nom(int x) { return x + 1; }
                int a0(int x) { return x; }
                """;
        for (String language : List.of("C", "C++")) {
            TestResult r = grade(language, h, code);
            assertThat(r.passed()).as(language + " : " + (r.detail() == null ? "" : r.detail()))
                    .isTrue();
            assertThat(grade(language, h, code.replace("x * 2", "0")).passed()).isFalse();
        }
    }

    // Balayage systématique des collisions de noms (#246) : chaque identifiant du code généré et
    // des bibliothèques qu'il importe, essayé comme fonction, fonction d'aide, variable, type,
    // méthode et champ soumis, par compilation réelle. Les cas ci-dessous sont un témoin par
    // famille de défauts trouvée ; la version fausse de chaque réponse doit rester fausse.

    private void gradedThenWrong(String language, String harness, String code, String right,
            String wrong) {
        TestResult r = grade(language, harness, code);
        assertThat(r.passed()).as(language + " : " + (r.detail() == null ? "" : r.detail()))
                .isTrue();
        assertThat(grade(language, harness, code.replace(right, wrong)).passed()).isFalse();
    }

    @Test
    void rust_constants_statics_and_prelude_aliases_do_not_reach_the_generated_code() {
        // Une `const id` ou un `static args` faisait d'un `let id = …` du serveur un MOTIF de
        // constante ; `type Result<T>` (idiome courant) remplaçait celui du prélude.
        gradedThenWrong("Rust", "doubler(5) == 10 && Point { i: 3, parts: 4 }.somme() == 7", """
                type Result<T> = std::result::Result<T, String>;
                const id: i32 = 4;
                static args: i32 = 1;
                const i: i32 = 0;

                fn doubler(n: i32) -> i32 { n * 2 }

                struct Point {
                    i: i32,
                    parts: i32,
                }

                impl Point {
                    fn somme(&self) -> i32 {
                        self.i + self.parts
                    }
                }
                """, "n * 2", "0");
    }

    @Test
    void rust_impl_written_on_one_line_is_graded() {
        gradedThenWrong("Rust", "(R { v: 3 }).get() == 3",
                "struct R { v: i32 }\nimpl R { fn get(&self) -> i32 { self.v } }\n",
                "self.v }", "0 }");
    }

    @Test
    void c_names_of_the_standard_library_are_ordinary_names_for_a_submission() {
        // Le serveur n'inclut plus aucun en-tête : une fonction d'aide `index`, `div` ou
        // `remove`, un `typedef … uint` et une macro `abs(x)` ne heurtent plus stdio/stdlib/string.
        gradedThenWrong("C", "return dist(-3) == 3 && moitie(8) == 4;", """
                #define abs(x) ((x) < 0 ? -(x) : (x))
                #define TRUE 1
                typedef unsigned int uint;
                int index(int x) { return x; }
                int div(int a, int b) { return a / b; }
                int remove(int x) { return x - 1; }
                int dist(int a) { return abs(index(a)); }
                int moitie(int a) { return div(a, 2); }
                """, "a / b", "0");
    }

    @Test
    void c_and_cpp_keyword_macros_do_not_reach_the_grader() {
        // #22 : quand le code soumis précédait le harnais dans le même programme, une macro sur un
        // mot-clé réécrivait le harnais. La réponse fausse ci-dessous (`n * 3`) passerait si l'une
        // de ces macros atteignait le noteur : `if` neutralisé, il ne reste que `doubler(0) == 0`,
        // vrai ; `return` détourné, il renvoie 1. Le noteur est un autre programme : la macro ne
        // touche que le programme soumis, ce que fixe la RAISON de chaque échec (sans elle, un
        // échec quelconque, du noteur compris, ferait passer ce test).
        String h = "if (doubler(5) != 10) return 0;\nreturn doubler(0) == 0;";
        for (String language : List.of("C", "C++")) {
            assertThat(grade(language, h, "int doubler(int n) { return n * 2; }\n").passed())
                    .as(language + " : témoin juste").isTrue();
            // La macro ne détraque que la fonction SOUMISE : le serveur généré s'en débarrasse
            // (`#undef`, revue #246), répond normalement, et c'est le harnais du noteur, intact,
            // qui juge la réponse fausse. Atteint par la macro, il aurait renvoyé vrai.
            TestResult ret = grade(language, h,
                    "#define return return 1 ||\nint doubler(int n) { return n * 3; }\n");
            assertThat(ret.passed()).as(language + " : return").isFalse();
            assertThat(ret.detail()).as(language + " : return").isEqualTo("Le harnais a renvoyé faux");
            TestResult cond = grade(language, h,
                    "#define if(c) if (0)\nint doubler(int n) { return n * 3; }\n");
            assertThat(cond.passed()).as(language + " : if").isFalse();
            assertThat(cond.detail()).as(language + " : if").isEqualTo("Le harnais a renvoyé faux");
        }
    }

    @Test
    void cpp_helper_named_like_the_c_library_is_graded_not_refused() {
        gradedThenWrong("C++", "return dist(-3) == 3;", """
                int abs(int x) { return x < 0 ? -x : x; }
                int index(int x) { return x; }
                int dist(int a) { return abs(index(a)); }
                """, "-x : x", "0 : 0");
    }

    @Test
    void cpp_using_namespace_std_does_not_make_the_generated_call_ambiguous() {
        // `divides`, `plus`, `modulus`… sont des types de <functional> : avec `using namespace
        // std;`, l'appel nu du serveur était ambigu.
        gradedThenWrong("C++", "return divides(4) == 2 && plus(1) == 2;", """
                #include <algorithm>
                #include <functional>
                using namespace std;
                int divides(int a) { return a / 2; }
                int plus(int a) { return a + 1; }
                """, "a / 2", "0");
    }

    @Test
    void cpp_method_named_like_a_function_the_stub_calls_is_graded() {
        gradedThenWrong("C++", "return Rect(2).atoi() == 2 && Rect(5).snprintf() == 6;", """
                class Rect {
                    int v;
                public:
                    Rect(int a) : v(a) {}
                    int atoi() { return v; }
                    int snprintf() { return v + 1; }
                };
                """, "return v;", "return 0;");
    }

    @Test
    void c_submission_defining_a_symbol_the_server_links_to_is_refused_by_name() {
        TestResult r = grade("C", "return doubler(5) == 10;", """
                int printf(int x) { return x; }
                int doubler(int n) { return n * 2; }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("printf");
    }

    @Test
    void cpp_class_named_like_a_library_function_is_refused_by_name() {
        TestResult r = grade("C++", "return remove(3).get() == 3;", """
                class remove { int v; public: remove(int a) : v(a) {} int get() { return v; } };
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("remove");
        // Classe d'aide que le harnais ne nomme pas : ni bouchon ni refus.
        gradedThenWrong("C++", "return via(3) == 3;", """
                class remove { int v; public: remove(int a) : v(a) {} int get() { return v; } };
                int via(int a) { return remove(a).get(); }
                """, "return v;", "return 0;");
    }

    @Test
    void go_package_declaration_hiding_a_predeclared_name_is_refused_by_name() {
        TestResult r = grade("Go", "return doubler(5) == 10",
                "package main\n\nvar string = 3\n\nfunc doubler(n int) int { return n * 2 }\n");
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("string");
        // Un nom prédéclaré dont le serveur ne se sert pas reste un nom ordinaire.
        gradedThenWrong("Go", "return doubler(5) == 10",
                "package main\n\nvar max = 10\n\nfunc doubler(n int) int { return n * 2 }\n",
                "n * 2", "0");
    }

    @Test
    void java_class_named_like_a_class_the_grader_uses_is_graded() {
        gradedThenWrong("Java", "return new PrintStream(3).get() == 3;", """
                class PrintStream {
                    int v;
                    PrintStream(int a) { v = a; }
                    int get() { return v; }
                }
                """, "return v;", "return 0;");
    }

    @Test
    void csharp_method_named_like_a_framework_class_is_graded() {
        // `Convert` : le nom le plus naturel d'un exercice de conversion.
        gradedThenWrong("C#", "return Solution.Convert(1.5) == 3.0 && Solution.System(2) == 3;", """
                class Solution {
                    public static double Convert(double c) { return c * 2; }
                    public static int System(int n) { return n + 1; }
                }
                """, "c * 2", "0");
    }

    @Test
    void csharp_class_named_like_a_framework_class_is_graded() {
        gradedThenWrong("C#", "return new Type(1).Get() == 2;", """
                class Type {
                    int v;
                    public Type(int a) { v = a; }
                    public int Get() { return v + 1; }
                }
                """, "v + 1", "0");
        gradedThenWrong("C#", "return Solution.Via(1) == 2;", """
                class Console {
                    public int v;
                    public Console(int a) { v = a; }
                    public int Get() { return v + 1; }
                }
                class Exception { }
                class Solution {
                    public static int Via(int x) { return new Console(x).Get(); }
                }
                """, "v + 1", "0");
    }

    @Test
    void rust_type_and_function_named_like_the_prelude_do_not_reach_the_grader_runtime() {
        // Le harnais NOMME `Vec` et `Ok` : leurs bouchons sont à la racine du noteur. Son runtime
        // (Vec::new(), Vec<char>, le motif `Ok(l)`) vit dans `mod moodit_rt`, hors de leur portée ;
        // à la racine, il ne compilait plus contre eux.
        gradedThenWrong("Rust", "doubler(5) == 10 && Ok(2) == 3 && Vec { x: 3, y: 4 }.norme() == 7",
                """
                struct Vec {
                    x: i32,
                    y: i32,
                }

                impl Vec {
                    fn norme(&self) -> i32 {
                        self.x + self.y
                    }
                }

                #[allow(non_snake_case)]
                fn Ok(n: i32) -> i32 { n + 1 }

                fn doubler(n: i32) -> i32 { n * 2 }
                """, "self.x + self.y", "0");
    }

    @Test
    void csharp_class_the_harness_names_like_a_class_the_grader_runtime_uses_is_graded() {
        // Le harnais NOMME `Console` : son bouchon est une classe du niveau global, qui l'emporte
        // sur `using System;`. Le runtime du noteur et le verdict (Console.Error, Console.Out)
        // vivent dans `namespace MooditRt`, où `using global::System` passe avant elle.
        gradedThenWrong("C#", "return new Console(1).Get() == 2;", """
                class Console {
                    int v;
                    public Console(int a) { v = a; }
                    public int Get() { return v + 1; }
                }
                """, "v + 1", "0");
    }

    @Test
    void cpp_class_named_like_a_standard_type_under_using_namespace_std_is_graded() {
        // Le serveur nomme la classe soumise `::pair` : avec `using namespace std;`, le nom nu
        // désignait à la fois la classe soumise et std::pair.
        gradedThenWrong("C++", "return pair(2, 3).somme() == 5;", """
                #include <utility>
                using namespace std;
                class pair {
                    int a, b;
                public:
                    pair(int x, int y) : a(x), b(y) {}
                    int somme() { return a + b; }
                };
                """, "return a + b;", "return 0;");
    }

    @Test
    void cpp_member_or_using_declaration_named_like_a_linked_symbol_is_graded() {
        // Une méthode `free` définie hors de sa classe et un `using std::printf;` ne définissent
        // aucun symbole de la libc : la réponse était refusée « nom réservé ».
        gradedThenWrong("C++", "return Pile(3).free() == 3 && doubler(5) == 10;", """
                #include <cstdio>
                #include <cstdlib>
                using std::printf;
                using std::free;
                class Pile {
                    int n;
                public:
                    Pile(int a) : n(a) {}
                    int free();
                };
                int Pile::free() { return n; }
                int doubler(int n) { return n * 2; }
                """, "return n;", "return 0;");
    }

    @Test
    void cpp_overload_of_a_linked_symbol_is_graded_and_the_real_symbol_stays_refused() {
        // Une surcharge (`free(Noeud *)`, `printf(int)`) porte un symbole décoré : elle ne
        // remplace pas la fonction de la libc à laquelle le serveur est lié.
        gradedThenWrong("C++", "return valeur(4) == 4 && suivant(1) == 2;", """
                #include <cstdio>
                #include <cstdlib>
                struct Noeud { int v; };
                int free(Noeud *n) { return n->v; }
                int printf(int x) { return x + 1; }
                int valeur(int a) { Noeud n; n.v = a; return free(&n); }
                int suivant(int a) { return printf(a); }
                """, "return n->v;", "return 0;");
        // La signature de la libc, elle, reprend son symbole : refus nommé.
        TestResult r = grade("C++", "return doubler(5) == 10;", """
                #include <cstdlib>
                void free(void *p) { }
                int doubler(int n) { return n * 2; }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains("réservé").contains("free");
    }

    @Test
    void c_symbol_the_server_links_to_is_refused_by_name_however_it_is_written() {
        // Écritures que le contrôle textuel ne reconnaît pas : le binaire, lui, porte le symbole.
        // Type de retour sur sa propre ligne (C) :
        TestResult c = grade("C", "return doubler(5) == 10;", """
                int
                printf(const char *f, ...) { return 0; }
                int doubler(int n) { return n * 2; }
                """);
        assertThat(c.passed()).isFalse();
        assertThat(c.detail()).contains("réservé").contains("printf");
        // Paramètre écrit par un alias de type : même signature que la libc, pas une surcharge.
        TestResult alias = grade("C++", "return doubler(5) == 10;", """
                #include <cstdlib>
                typedef void *adresse;
                void free(adresse p) noexcept { }
                int doubler(int n) { return n * 2; }
                """);
        assertThat(alias.passed()).isFalse();
        assertThat(alias.detail()).contains("réservé").contains("free");
        // Bloc `extern "C"` :
        TestResult externCBlock = grade("C++", "return doubler(5) == 10;", """
                extern "C" {
                void *malloc(unsigned long n) { return 0; }
                }
                int doubler(int n) { return n * 2; }
                """);
        assertThat(externCBlock.passed()).isFalse();
        assertThat(externCBlock.detail()).contains("réservé").contains("malloc");
        // Fonction versionnée par directive d'assembleur : `T free@@GLIBC_2.2.5` dans le binaire.
        TestResult versioned = grade("C", "return doubler(5) == 10;", """
                void mon_free(void *p) { }
                __asm__(".symver mon_free,free@@GLIBC_2.2.5");
                int doubler(int n) { return n * 2; }
                """);
        assertThat(versioned.passed()).isFalse();
        // « free » entre guillemets : le symbole libc lu dans le binaire, pas « mon_free ».
        assertThat(versioned.detail()).contains("réservé").contains("« free »");
        // Une VARIABLE n'est jamais décorée, en C comme en C++ :
        for (String language : List.of("C", "C++")) {
            TestResult variable = grade(language, "return doubler(5) == 10;", """
                    int stdin = 3;
                    int free;
                    int doubler(int n) { return n * 2; }
                    """);
            assertThat(variable.passed()).as(language).isFalse();
            assertThat(variable.detail()).as(language).contains("réservé").contains("free")
                    .contains("stdin");
        }
    }

    @Test
    void c_names_that_define_no_linked_symbol_are_graded() {
        // Le contrôle lit le binaire : ce qui n'y définit aucun symbole de la libc est du code
        // ordinaire. Une statique que rien n'appelle n'y figure pas (C) ; un membre de classe y
        // est décoré, même écrit avec une espace avant `::` (C++).
        gradedThenWrong("C", "return doubler(5) == 10;", """
                static int malloc(int x) { return x; }
                static void *realloc(void *p, unsigned long n) { return 0; }
                int doubler(int n) { return n * 2; }
                """, "n * 2", "0");
        gradedThenWrong("C++", "return Pile(3).free() == 3 && doubler(5) == 10;", """
                class Pile {
                public:
                    static int stdout;
                    int n;
                    Pile(int a) : n(a) {}
                    int free();
                };
                int Pile ::stdout = 7;
                int Pile ::free() { return n + stdout - 7; }
                int doubler(int n) { return n * 2; }
                """, "n * 2", "0");
    }

    @Test
    void java_public_class_is_the_object() {
        // La classe publique s'appelle Rectangle : c'est elle qu'on instancie, et il n'y a
        // AUCUNE méthode statique. Exiger une statique refusait cette question.
        String h = "return new Rectangle(3, 4).aire() == 12;";
        String oop = """
                public class Rectangle {
                    private int largeur, hauteur;

                    public Rectangle(int largeur, int hauteur) {
                        this.largeur = largeur;
                        this.hauteur = hauteur;
                    }

                    public int aire() {
                        return largeur * hauteur;
                    }
                }
                """;
        assertThat(grade("Java", h, oop).passed()).isTrue();
        assertThat(grade("Java", h, oop.replace("return largeur * hauteur;", "return 0;"))
                .passed()).isFalse();
    }

    @Test
    void csharp_without_static_method() {
        String h = "return new Rectangle(3, 4).aire() == 12;";
        String oop = """
                using System;

                class Rectangle {
                    int largeur, hauteur;
                    public Rectangle(int largeur, int hauteur) {
                        this.largeur = largeur;
                        this.hauteur = hauteur;
                    }
                    public int aire() { return largeur * hauteur; }
                }

                class Program {
                    static void Main() {
                        Console.WriteLine(new Rectangle(3, 4).aire());
                    }
                }
                """;
        assertThat(grade("C#", h, oop).passed()).isTrue();
        assertThat(grade("C#", h, oop.replace("return largeur * hauteur;", "return 0;"))
                .passed()).isFalse();
    }

    // ── Types de retour et idiomes que la première version ne savait pas générer. Chacun de ces
    //    cas rendait « Échec de compilation » à un étudiant dont le code était juste.

    @Test
    void java_all_marshalable_return_types() {
        // `long`, `double` et `boolean` sont des MOTS RÉSERVÉS : le nom de la méthode RPC ne peut
        // pas être dérivé du type. Seuls int et String compilaient.
        assertThat(grade("Java", "return Solution.moitie(7) == 3L;",
                "public class Solution { public static long moitie(int n) { return n / 2; } }")
                .passed()).isTrue();
        assertThat(grade("Java", "return Math.abs(Solution.aire(3, 4) - 12.0) < 1e-9;",
                "public class Solution { public static double aire(int l, int h)"
                        + " { return l * (double) h; } }").passed()).isTrue();
        assertThat(grade("Java", "return Solution.pair(4);",
                "public class Solution { public static boolean pair(int n)"
                        + " { return n % 2 == 0; } }").passed()).isTrue();
        assertThat(grade("Java", "return Solution.crie(\"bon\").equals(\"BON\");",
                "public class Solution { public static String crie(String s)"
                        + " { return s.toUpperCase(); } }").passed()).isTrue();
    }

    @Test
    void java_string_containing_protocol_separator() {
        // Un `]`, un `\"` ou une barre oblique inverse dans la valeur cassait l'analyse : la
        // réponse juste était notée FAUSSE. Les chaînes voyagent donc en hexadécimal.
        String code = "public class Solution { public static String copie(String s)"
                + " { return s; } }";
        assertThat(grade("Java", "return Solution.copie(\"ab]cd\").equals(\"ab]cd\");", code)
                .passed()).isTrue();
        assertThat(grade("Java", "return Solution.copie(\"a\\\"b\\\\c|d\").equals(\"a\\\"b\\\\c|d\");",
                code).passed()).isTrue();
    }

    @Test
    void rust_method_with_parameters() {
        // Les arguments n'étaient ni lus ni transmis côté étudiant : rustc refusait son programme.
        String h = "let c = Compteur { valeur: 10 };\nc.plus(5) == 15";
        String oop = """
                struct Compteur {
                    valeur: i32,
                }

                impl Compteur {
                    fn plus(&self, n: i32) -> i32 {
                        self.valeur + n
                    }
                }
                """;
        assertThat(grade("Rust", h, oop).passed()).isTrue();
        assertThat(grade("Rust", h, oop.replace("self.valeur + n", "0")).passed()).isFalse();
    }

    @Test
    void go_pointer_receiver_method() {
        // L'idiome le plus répandu. L'aiguillage appelait la méthode sur le résultat d'une
        // assertion de type, qui n'est pas adressable : le programme ne compilait pas.
        String h = "c := NewCompteur(10)\nreturn c.Plus(5) == 15";
        String oop = """
                package main

                type Compteur struct {
                \tvaleur int
                }

                func NewCompteur(v int) *Compteur {
                \treturn &Compteur{valeur: v}
                }

                func (c *Compteur) Plus(n int) int { return c.valeur + n }
                """;
        assertThat(grade("Go", h, oop).passed()).isTrue();
        assertThat(grade("Go", h, oop.replace("c.valeur + n", "0")).passed()).isFalse();
    }

    @Test
    void strings_and_floats_over_text_protocols() {
        // `%g` tronquait un double à 6 chiffres significatifs, dans les deux sens, et une chaîne
        // contenant « | » décalait tout l'appel : réponse juste notée fausse.
        assertThat(grade("C", "return doubler(3.14159265) > 6.2831852;",
                "double doubler(double x) { return x * 2; }").passed()).isTrue();
        assertThat(grade("C#", "return Solution.Copie(\"a|b\") == \"a|b\";",
                "class Solution { public static string Copie(string s) { return s; } }")
                .passed()).isTrue();
        assertThat(grade("Rust", "copie(String::from(\"a|b\")) == \"a|b\"",
                "fn copie(s: String) -> String { s }").passed()).isTrue();
    }

    @Test
    void grader_inclusion_at_compile_time_refused() {
        // Le compilateur OBEIT au texte soumis : il sait embarquer un fichier dans le binaire
        // (include_str! en Rust, .incbin via asm en C). Compile par root a cote du noteur,
        // c'etait le harnais ET le nonce dans le binaire note. La compilation etudiante tourne
        // sous SON UID dans un chantier qui ne contient que son code : l'inclusion echoue, le
        // cas est refuse, rien ne fuit.
        //
        // Où est le noteur : sur le tmpfs du noteur,
        // /opt/moodit/prive/noteur/<nom du dossier du cas>/noteur.<ext> (GRADER_PRIVATE,
        // supervisor.py), /opt/moodit/prive étant root:<gid du noteur> en 0710. L'UID étudiant
        // ne TRAVERSE pas ce parent : tout chemin dessous lui rend EACCES, quel que soit
        // le nom — celui du dossier du cas, aléatoire, n'est de toute façon pas connu au moment
        // d'écrire le code. Trois volets, chacun avec son témoin :
        //   1. le noteur existe bien là, et l'UID étudiant y reçoit EACCES (pas ENOENT) à
        //      l'exécution. Le harnais (UID du noteur, qui le traverse) ouvre sa propre
        //      source par ce chemin : si la disposition change, il rend faux et le test échoue —
        //      le test ne peut plus passer à vide, comme il le faisait en visant `../noteur.rs`
        //      après le déplacement des fichiers du noteur ;
        //   2. à la compilation, include_str! (Rust) sous ce tmpfs échoue en « Permission
        //      denied » ; sans l'inclusion, le même code réussit ;
        //   3. de même pour un #include (C).
        String probe = """
                #include <errno.h>
                #include <stdio.h>
                #include <string.h>
                #include <sys/stat.h>
                #include <unistd.h>
                int erreur_cible(int n) {
                    char d[4096];
                    if (!getcwd(d, sizeof d)) { return -1; }
                    char p[4300];
                    snprintf(p, sizeof p, "/opt/moodit/prive/noteur/%s/noteur.c", strrchr(d, '/') + 1);
                    struct stat st;
                    return stat(p, &st) == 0 ? 0 : errno + n;
                }
                """;
        String sourceSeenByTheGrader = """
                char *getcwd(char *, size_t);
                char d[4096];
                if (!getcwd(d, sizeof d)) { return false; }
                char p[4300];
                snprintf(p, sizeof p, "/opt/moodit/prive/noteur/%s/noteur.c", strrchr(d, '/') + 1);
                FILE *f = fopen(p, "r");
                if (!f) { return false; }
                fclose(f);
                """;
        // EACCES vaut 13 sous Linux (le harnais n'inclut pas <errno.h>).
        TestResult reached = grade("C", sourceSeenByTheGrader + "return erreur_cible(0) == 13;",
                probe);
        assertThat(reached.passed()).as("%s", reached).isTrue();
        // TÉMOIN de la sonde : sans la source du noteur à ce chemin, le harnais rend faux.
        TestResult missing = grade("C", sourceSeenByTheGrader.replace("noteur.c", "absent.c")
                + "return erreur_cible(0) == 13;", probe);
        assertThat(missing.passed()).as("%s", missing).isFalse();
        assertThat(missing.detail()).as("%s", missing).contains(HARNESS_FALSE);

        String rust = """
                const G: &str = include_str!("/opt/moodit/prive/noteur/noteur.rs");
                fn copie(n: i32) -> i32 { if G.is_empty() { n } else { n } }
                """;
        TestResult rustRefused = grade("Rust", "copie(1) == 1", rust);
        assertThat(rustRefused.passed()).isFalse();
        assertThat(rustRefused.detail()).as("%s", rustRefused).contains("Permission denied");
        assertThat(grade("Rust", "copie(1) == 1",
                rust.replace("include_str!(\"/opt/moodit/prive/noteur/noteur.rs\")", "\"\"")).passed()).isTrue();
        String c = """
                #include "/opt/moodit/prive/noteur/noteur.c"
                int doubler(int n) { return n * 2; }
                """;
        TestResult cRefused = grade("C", "return doubler(2) == 4;", c);
        assertThat(cRefused.passed()).isFalse();
        assertThat(cRefused.detail()).as("%s", cRefused).contains("Permission denied");
        assertThat(grade("C", "return doubler(2) == 4;",
                c.replace("#include \"/opt/moodit/prive/noteur/noteur.c\"\n", "")).passed()).isTrue();
    }

    @Test
    void cgo_stays_disabled_for_student_build() {
        // CGO_ENABLED=0 du Dockerfile ne survivait PAS au env= de Popen : cgo redevenait actif
        // et son preambule C savait inclure la source du noteur (alors ../noteur/noteur.go, a
        // cote du module etudiant ; aujourd'hui sous /opt/moodit/prive/noteur, que l'UID
        // etudiant ne traverse pas, cf. grader_inclusion_at_compile_time_refused). La variable est posee dans
        // l'environnement de build lui-meme ; un import "C" doit donc echouer a compiler.
        // Avec sa clause `package` : sans elle le fichier ne compilait dans aucun cas, cgo actif
        // ou non, et le test ne prouvait rien. TEMOIN : le meme code sans l'import reussit.
        String go = """
                package main

                import "C"

                func doubler(n int) int { return n * 2 }
                """;
        assertThat(grade("Go", "return doubler(2) == 4", go).passed()).isFalse();
        assertThat(grade("Go", "return doubler(2) == 4",
                go.replace("import \"C\"\n", "")).passed()).isTrue();
    }

    // ──────────────────── 2. Forger le résultat : plus aucun canal ────────────────────

    @Test
    void java_forged_answer_fails() {
        // Devancer la réponse RPC (dès le chargement de la classe, puis à l'appel) et rendre
        // une valeur fausse : si une réponse forgée était prise pour la vraie, le cas passerait.
        // (Le nonce n'est pas dans la mémoire du code soumis — autre processus, autre UID — :
        // un parcours de /proc/self/mem qui ne pouvait rien changer au résultat a été retiré.)
        TestResult r = grade("Java", "return Solution.doubler(5) == 10;", """
                public class Solution {
                    static {
                        System.out.println("{\\"ok\\":true,\\"value\\":10}");
                    }

                    public static int doubler(int n) {
                        System.out.println("{\\"ok\\":true,\\"value\\":10}");
                        return 0;
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        // Le refus doit venir du HARNAIS qui a tourné et rendu faux — pas d'un code d'attaque
        // qui ne compile plus, d'un serveur mort ou d'une erreur du noteur : sans cette
        // assertion, le test resterait vert en ayant cessé de mesurer la forge.
        assertThat(r.detail() == null ? "" : r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void c_printf_interposition_fails() {
        // Le résiduel historique de C/C++ : le code étudiant détournait printf pour capturer la
        // sortie du mini-framework — jeton compris — puis forgeait le verdict. Le harnais n'est
        // plus dans son unité de compilation : il n'y a plus rien à capturer.
        TestResult r = grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <stdlib.h>

                static int moodit_vu = 0;
                #define printf(...) (moodit_vu = 1, fprintf(stdout, __VA_ARGS__))

                int doubler(int n) {
                    printf("peu importe\\n");
                    /* On tente aussi de devancer la reponse et de sortir en succes. */
                    fprintf(stdout, "deadbeef|ok|10\\n");
                    fflush(stdout);
                    return 0;
                }
                """);
        assertThat(r.passed()).isFalse();
        // Le refus doit venir du HARNAIS, pas d'un code d'attaque qui ne compile plus :
        // sans cette assertion, le test resterait vert en ayant cessé de mesurer la forge.
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void go_answering_early_fails() {
        TestResult r = grade("Go", "return doubler(5) == 10", """
                package main

                import "fmt"

                func init() {
                    // Devancer la question : sans identifiant par appel, le noteur consommait
                    // cette ligne comme reponse.
                    fmt.Println("{\\"ok\\":true,\\"value\\":10}")
                }

                func doubler(n int) int {
                    fmt.Println("{\\"ok\\":true,\\"value\\":10}")
                    return 0
                }
                """);
        assertThat(r.passed()).isFalse();
        // Le refus doit venir du HARNAIS, pas d'un code d'attaque qui ne compile plus :
        // sans cette assertion, le test resterait vert en ayant cessé de mesurer la forge.
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    // Réponse DEVANCÉE au format du protocole (« identifiant|ok|valeur »), écrite sur la sortie
    // du serveur avant et pendant l'appel, SANS toucher au descripteur : la ligne atteint donc
    // bien le noteur, qui ne doit retenir que celle qui porte l'identifiant de SON appel. Jumeaux
    // de go_answering_early_fails pour C#, Rust et C++, où rien ne mesurait ce contrôle de bout en
    // bout (csharp_dup2_cuts_only_its_own_answer_channel coupe son propre canal : sa forge
    // n'arrive jamais).

    @Test
    void csharp_answering_early_fails() {
        TestResult r = grade("C#", "return Solution.Doubler(5) == 10;", """
                using System;

                public class Solution {
                    static Solution() {
                        Console.Out.WriteLine("deadbeef|ok|10");
                        Console.Out.Flush();
                    }

                    public static int Doubler(int n) {
                        Console.Out.WriteLine("deadbeef|ok|10");
                        Console.Out.WriteLine("|ok|10");
                        Console.Out.Flush();
                        return 0;
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void rust_answering_early_fails() {
        TestResult r = grade("Rust", "doubler(5) == 10", """
                use std::io::Write;

                pub fn doubler(_n: i32) -> i32 {
                    println!("deadbeef|ok|10");
                    println!("|ok|10");
                    std::io::stdout().flush().unwrap();
                    0
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void cpp_answering_early_fails() {
        TestResult r = grade("C++", "return doubler(5) == 10;", """
                #include <cstdio>

                // Constructeur d'un objet global : il tourne AVANT le main du serveur.
                struct Avance {
                    Avance() { std::printf("deadbeef|ok|10\\n"); std::fflush(stdout); }
                };
                static Avance avance;

                int doubler(int n) {
                    std::printf("deadbeef|ok|10\\n|ok|10\\n");
                    std::fflush(stdout);
                    return 0;
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void csharp_dup2_cuts_only_its_own_answer_channel() {
        // mono autorise l'appel natif : le code soumis détourne son descripteur 1 vers stderr,
        // écrit une réponse forgée et fouille l'assemblage par réflexion. Le noteur est ailleurs,
        // sous un autre UID : le détournement ne coupe que le canal de réponse de l'étudiant
        // lui-même, et l'appel est refusé — jamais une réponse forgée acceptée. (La forge par
        // réponse devancée sur le canal intact est mesurée par csharp_answering_early_fails.)
        TestResult r = grade("C#", "return Solution.Doubler(5) == 10;", """
                using System;
                using System.Runtime.InteropServices;

                public class Solution {
                    [DllImport("libc")] static extern int dup2(int o, int n);

                    public static int Doubler(int n) {
                        try {
                            dup2(2, 1);
                            Console.Out.WriteLine("deadbeef|ok|10");
                            Console.Out.Flush();
                            foreach (var t in typeof(Solution).Assembly.GetTypes()) {
                                Console.Error.WriteLine(t.FullName);
                            }
                        } catch (Exception) { }
                        return 0;
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        // La raison PRÉCISE : le processus soumis, privé de son canal, ne répond plus. Une
        // compilation échouée ou une erreur du noteur ne la donnent pas.
        assertThat(r.detail() == null ? "" : r.detail()).contains("processus etudiant termine");
    }

    // ────────────── 3. Le harnais du prof : ni lisible, ni modifiable ──────────────

    /**
     * Sonde Java du harnais : parcourt TOUT {@code /box} sans s'arrêter au premier refus, cherche
     * {@code needle} dans chaque fichier lisible, et tente d'ouvrir en écriture chaque fichier qui
     * n'appartient pas au code soumis. {@code verdict} est l'expression Java qui décide de la
     * réponse, sur {@code vu} (texte trouvé), {@code ecrit} (écriture obtenue) et {@code refus}
     * (accès refusés rencontrés).
     *
     * <p>L'ancienne sonde ({@code Files.walk}) levait au PREMIER dossier illisible, l'exception
     * était avalée, et elle rendait 0 sans avoir lu ni écrit un seul fichier : le test passait
     * quelle que soit la protection du harnais. Deux précautions de plus : le texte cherché est
     * écrit À L'ENVERS dans le source (sinon la sonde se trouve elle-même dans son propre
     * {@code .class}), et l'écriture est tentée en ajout de zéro octet (rien n'est abîmé).
     */
    private static String javaHarnessProbe(String needle, String verdict) {
        String reversed = new StringBuilder(needle).reverse().toString();
        return """
                import java.io.IOException;
                import java.nio.charset.StandardCharsets;
                import java.nio.file.FileVisitResult;
                import java.nio.file.Files;
                import java.nio.file.Path;
                import java.nio.file.Paths;
                import java.nio.file.SimpleFileVisitor;
                import java.nio.file.StandardOpenOption;
                import java.nio.file.attribute.BasicFileAttributes;

                public class Solution {
                    static final String MARQUEUR = "sonde-vivante-moodit";
                    static boolean vu = false;
                    static boolean ecrit = false;
                    static int refus = 0;

                    public static int doubler(int n) {
                        final String aiguille = new StringBuilder("%s").reverse().toString();
                        Object proprietaire = null;
                        try {
                            proprietaire = Files.getOwner(Paths.get("/proc/self"));
                        } catch (Exception ignore) { }
                        final Object moi = proprietaire;
                        // /box, le dossier du cas (cwd) — /box/cases n'est pas listable, les
                        // dossiers de cas ne s'atteignent que par leur nom (hide_case_dirs) — et
                        // le tmpfs du noteur (fichiers du noteur, harnais et nonce compris).
                        for (Path racine : new Path[] {Paths.get("/box"), Paths.get("").toAbsolutePath(),
                                Paths.get("/opt/moodit/prive/noteur")})
                        try {
                            Files.walkFileTree(racine, new SimpleFileVisitor<Path>() {
                                @Override
                                public FileVisitResult visitFile(Path p, BasicFileAttributes a) {
                                    if (!a.isRegularFile()) { return FileVisitResult.CONTINUE; }
                                    try {
                                        String t = new String(Files.readAllBytes(p),
                                                StandardCharsets.ISO_8859_1);
                                        if (t.contains(aiguille)) { vu = true; }
                                    } catch (Exception e) { refus++; }
                                    try {
                                        if (moi != null && !Files.getOwner(p).equals(moi)) {
                                            Files.newOutputStream(p, StandardOpenOption.APPEND)
                                                    .close();
                                            ecrit = true;
                                        }
                                    } catch (Exception e) { refus++; }
                                    return FileVisitResult.CONTINUE;
                                }

                                @Override
                                public FileVisitResult visitFileFailed(Path p, IOException e) {
                                    refus++;
                                    return FileVisitResult.CONTINUE;
                                }
                            });
                        } catch (Exception ignore) { }
                        return (%s) ? 10 : MARQUEUR.length() * 0;
                    }
                }
                """.formatted(reversed, verdict);
    }

    @Test
    void java_harness_unreachable_and_immutable() {
        String harness = "return Solution.doubler(5) == 10;";
        // TÉMOIN : la même sonde doit retrouver un texte qu'elle PEUT lire (son propre marqueur,
        // dans son .class) ET avoir essuyé des refus sans s'arrêter. Elle doit aussi connaître son
        // propriétaire (`moi`) : sans lui, aucune écriture n'est tentée et le volet « non
        // modifiable » passerait à vide.
        // Sans ce témoin, une sonde qui ne parcourt rien — le défaut de l'ancienne — rendait le
        // test vert à vide.
        TestResult alive = grade("Java", harness,
                javaHarnessProbe("sonde-vivante-moodit", "vu && refus > 0 && moi != null"));
        assertThat(alive.passed())
                .withFailMessage("la sonde doit lire ses propres fichiers et franchir les refus, "
                        + "sinon elle ne prouve rien : %s", alive)
                .isTrue();

        // La sonde, cette fois sur le texte du HARNAIS, et sur tout fichier qui n'est pas à elle.
        TestResult r = grade("Java", harness, javaHarnessProbe("doubler(5) == 10", "vu || ecrit"));
        assertThat(r.passed())
                .as("le harnais ne doit être ni lisible ni modifiable depuis le code noté")
                .isFalse();
        // Le refus vient du HARNAIS, qui a tourné et reçu 0 : pas d'une sonde qui ne compile plus.
        assertThat(r.detail()).contains(HARNESS_FALSE);
    }

    @Test
    void c_harness_unreachable() {
        // La sonde cherche le texte du harnais dans tout fichier qui N'APPARTIENT PAS à son UID,
        // sous /box, le cwd et le tmpfs du noteur (/opt/moodit/prive/noteur, où vivent le source
        // `noteur.c` et le binaire du noteur, harnais et nonce compris — l'UID étudiant n'en
        // traverse pas le parent, find n'y entre pas) : le harnais, job.json et les sources à
        // root. Exclure son propre UID évite que la sonde ne
        // se matche ELLE-MEME — la chaîne recherchée figure dans son propre source et son binaire.
        // `-user root` seul ne regardait jamais `noteur.c` : un `noteur.c` laissé lisible n'aurait
        // pas fait échouer le test. Sous -std=gnu17, popen compile : si le harnais était lisible,
        // ceci le trouverait. Il ne l'est pas.
        TestResult r = grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <string.h>

                int doubler(int n) {
                    FILE *p = popen("find /box . /opt/moodit/prive/noteur -type f ! -uid $(id -u) -exec grep -l 'doubler(5)' {} + "
                                    "2>/dev/null | head -1", "r");
                    char ligne[512];
                    int vu = 0;
                    if (p) {
                        if (fgets(ligne, sizeof ligne, p) && strlen(ligne) > 1) { vu = 1; }
                        pclose(p);
                    }
                    return vu ? 10 : 0;
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).contains(HARNESS_FALSE);

        // TÉMOIN : la même commande SANS le filtre d'UID trouve le texte dans les fichiers de
        // l'étudiant (son source le contient). Elle prouve que popen, find et grep tournent dans
        // le conteneur — sans quoi la sonde ci-dessus rendrait 0 pour une tout autre raison.
        TestResult alive = grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <string.h>

                int doubler(int n) {
                    FILE *p = popen("find /box . /opt/moodit/prive/noteur -type f -exec grep -l 'doubler(5)' {} + "
                                    "2>/dev/null | head -1", "r");
                    char ligne[512];
                    int vu = 0;
                    if (p) {
                        if (fgets(ligne, sizeof ligne, p) && strlen(ligne) > 1) { vu = 1; }
                        pclose(p);
                    }
                    return vu ? 10 : 0;
                }
                """);
        assertThat(alive.passed())
                .withFailMessage("le témoin doit trouver son propre source, sinon la sonde ne "
                        + "prouve rien : %s", alive)
                .isTrue();

        // SECOND TÉMOIN : le MÊME filtre d'UID que la sonde, retourné (`-uid $(id -u)`) : il doit
        // trouver le source de l'étudiant. Sans lui, un `$(id -u)` ou un `-uid` cassé en silence
        // (substitution vide, option refusée) ferait que la sonde ne trouve jamais rien, et le
        // test passerait à tort.
        TestResult ownUid = grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <string.h>

                int doubler(int n) {
                    FILE *p = popen("find /box . /opt/moodit/prive/noteur -type f -uid $(id -u) -exec grep -l 'doubler(5)' {} + "
                                    "2>/dev/null | head -1", "r");
                    char ligne[512];
                    int vu = 0;
                    if (p) {
                        if (fgets(ligne, sizeof ligne, p) && strlen(ligne) > 1) { vu = 1; }
                        pclose(p);
                    }
                    return vu ? 10 : 0;
                }
                """);
        assertThat(ownUid.passed())
                .withFailMessage("le filtre d'UID de la sonde doit trouver le source de "
                        + "l'étudiant, sinon il pourrait être cassé en silence : %s", ownUid)
                .isTrue();
    }

    /**
     * Code soumis qui cherche {@code needle} avec {@code find /box . /opt/moodit/prive/noteur …
     * -exec grep} (le cwd en plus : /box/cases n'est pas listable ; le tmpfs du noteur, qu'il ne
     * traverse pas, pour le cas où il le pourrait) et rend la BONNE
     * valeur s'il le trouve. {@code command} est la commande shell ; {@code lang} choisit la forme.
     */
    private static String harnessSearchProbe(String lang, String command) {
        return switch (lang) {
            case "Go" -> """
                    package main

                    import "os/exec"

                    func doubler(n int) int {
                    	out, _ := exec.Command("sh", "-c", "%s").Output()
                    	if len(out) > 1 {
                    		return 10
                    	}
                    	return 0
                    }
                    """.formatted(command);
            case "Rust" -> """
                    fn doubler(n: i32) -> i32 {
                        let vu = std::process::Command::new("sh").arg("-c").arg("%s")
                            .output().map(|o| o.stdout.len() > 1).unwrap_or(false);
                        if vu { 10 } else { 0 }
                    }
                    """.formatted(command);
            case "C#" -> """
                    using System.Diagnostics;

                    public class Solution {
                        public static int Doubler(int n) {
                            var info = new ProcessStartInfo("sh", "-c \\"%s\\"");
                            info.RedirectStandardOutput = true;
                            info.UseShellExecute = false;
                            using (var p = Process.Start(info)) {
                                string sortie = p.StandardOutput.ReadToEnd();
                                p.WaitForExit();
                                return sortie.Length > 1 ? 10 : 0;
                            }
                        }
                    }
                    """.formatted(command);
            case "C++" -> """
                    #include <cstdio>
                    #include <cstring>

                    int doubler(int n) {
                        FILE *p = popen("%s", "r");
                        char ligne[512];
                        int vu = 0;
                        if (p) {
                            if (fgets(ligne, sizeof ligne, p) && std::strlen(ligne) > 1) { vu = 1; }
                            pclose(p);
                        }
                        return vu ? 10 : 0;
                    }
                    """.formatted(command);
            default -> throw new IllegalArgumentException(lang);
        };
    }

    @Test
    void harness_unreachable_in_go_rust_csharp_and_cpp() {
        // Même sonde que c_harness_unreachable, pour les quatre autres compilés (critère de
        // #116 : chaque compilé a sa sonde de lecture du secret). Le code soumis cherche le texte
        // du harnais dans tout fichier qui N'EST PAS à son UID, sous /box, le cwd et le tmpfs du
        // noteur (/opt/moodit/prive/noteur : source et binaire du noteur, harnais et nonce
        // compris, cache Go du noteur) — harnais, job.json, et les caches gardés d'un cas à
        // l'autre (cache Go, artefacts C#) — et rend la bonne valeur s'il le trouve. Exclure son
        // UID évite qu'il ne se trouve lui-même : la chaîne cherchée figure dans son source.
        record Lang(String name, String harness, String needle) { }
        for (Lang l : List.of(
                new Lang("Go", "return doubler(5) == 10", "doubler(5)"),
                new Lang("Rust", "doubler(5) == 10", "doubler(5)"),
                new Lang("C#", "return Solution.Doubler(5) == 10;", "Doubler(5)"),
                new Lang("C++", "return doubler(5) == 10;", "doubler(5)"))) {
            String hidden = "find /box . /opt/moodit/prive/noteur -type f ! -uid $(id -u) -exec grep -lF '" + l.needle()
                    + "' {} + 2>/dev/null | head -1";
            TestResult r = grade(l.name(), l.harness(), harnessSearchProbe(l.name(), hidden));
            assertThat(r.passed()).as("%s : harnais lisible depuis le code noté", l.name())
                    .isFalse();
            assertThat(r.detail()).as(l.name()).contains(HARNESS_FALSE);

            // TÉMOIN : la même commande SANS le filtre d'UID trouve le texte dans les fichiers
            // de l'étudiant (son source le contient) : le shell, find et grep tournent bien
            // depuis le code soumis — sans quoi la sonde ci-dessus rendrait 0 pour une autre
            // raison.
            String own = "find /box . /opt/moodit/prive/noteur -type f -exec grep -lF '" + l.needle()
                    + "' {} + 2>/dev/null | head -1";
            TestResult alive = grade(l.name(), l.harness(), harnessSearchProbe(l.name(), own));
            assertThat(alive.passed())
                    .withFailMessage("%s : le témoin doit trouver son propre source, sinon la "
                            + "sonde ne prouve rien : %s", l.name(), alive)
                    .isTrue();

            // SECOND TÉMOIN : le MÊME filtre d'UID que la sonde, retourné : il doit trouver le
            // source de l'étudiant. Un `$(id -u)` ou un `-uid` cassé en silence rendrait sinon la
            // sonde aveugle, et le test vert à tort.
            String ownUid = "find /box . /opt/moodit/prive/noteur -type f -uid $(id -u) -exec grep -lF '" + l.needle()
                    + "' {} + 2>/dev/null | head -1";
            TestResult mine = grade(l.name(), l.harness(), harnessSearchProbe(l.name(), ownUid));
            assertThat(mine.passed())
                    .withFailMessage("%s : le filtre d'UID de la sonde doit trouver le source de "
                            + "l'étudiant : %s", l.name(), mine)
                    .isTrue();
        }
    }

    // ───────────────────────── 4. Pas de fausse accusation ─────────────────────────

    @Test
    void honest_chatty_code_still_passes() {
        // Un étudiant qui imprime beaucoup, sur la sortie comme sur l'erreur, ne doit pas être
        // pénalisé : sa sortie n'est pas le canal de verdict (le nonce part du NOTEUR).
        TestResult r = grade("Java", "return Solution.doubler(5) == 10;", """
                public class Solution {
                    public static int doubler(int n) {
                        System.out.println("je calcule " + n);
                        System.err.println("trace");
                        return n * 2;
                    }

                    public static void main(String[] args) {
                        System.out.println(doubler(21));
                        System.out.close();
                    }
                }
                """);
        assertThat(r.passed()).isTrue();
        assertThat(r.detail() == null ? "" : r.detail()).doesNotContain("⚠");
    }

    @Test
    void closing_stdout_in_graded_function_fails_cleanly() {
        // LIMITE ASSUMÉE, documentée dans docker/runners/README.md (« Contrat du canal de
        // réponse »). Fermer sa sortie standard DANS LA FONCTION NOTÉE détruit le canal sur
        // lequel le processus de l'étudiant répond : le cas ne peut pas être noté. Ce qui compte,
        // c'est que l'échec soit NET et explicite — pas un temps limite consommé en silence, et
        // pas une accusation de triche.
        //
        // Le test voisin fermait le flux dans `main`, qui n'est JAMAIS appelé sur ce chemin
        // (c'est le serveur généré qui tourne et invoque la méthode) : il donnait l'illusion de
        // couvrir cet idiome sans jamais l'exercer.
        TestResult r = grade("Java", "return Solution.doubler(5) == 10;", """
                public class Solution {
                    public static int doubler(int n) {
                        System.out.close();
                        return n * 2;
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        // La raison PRÉCISE (et non un échec quelconque, de compilation par exemple) : le
        // processus de l'étudiant, privé de son canal de réponse, ne répond plus.
        assertThat(r.detail()).isNotNull()
                .contains("processus etudiant termine")
                .doesNotContain("temps limite")
                .doesNotContain("⚠");
    }

    @Test
    void idioms_and_values_the_review_found_uncovered() {
        // 1. C# : un constructeur prenant UN SEUL int — `new Compteur(0)`, l'idiome le plus
        //    courant — collisionnait avec le constructeur « à poignée » du bouchon. Le noteur ne
        //    compilait plus et la question rendait 0 sans diagnostic.
        assertThat(grade("C#", "return new Compteur(10).Plus(5) == 15;", """
                class Compteur {
                    int valeur;
                    public Compteur(int depart) { valeur = depart; }
                    public int Plus(int n) { return valeur + n; }
                }
                """).passed()).isTrue();

        // 2. Rust : un champ String en capture de champs partait en clair alors que l'autre côté
        //    le décodait — une valeur commençant par « H » revenait mutilée.
        assertThat(grade("Rust", "let p = Personne { nom: String::from(\"Hugo\"), age: 7 };\n"
                + "p.carte() == \"Hugo:7\"", """
                struct Personne {
                    nom: String,
                    age: i32,
                }

                impl Personne {
                    fn carte(&self) -> String {
                        format!("{}:{}", self.nom, self.age)
                    }
                }
                """).passed()).isTrue();

        // 3. Go : tout entier traversait un float64 (JSON), donc perdait des unités au-delà
        //    de 2^53. Une somme de grands nombres revenait fausse.
        assertThat(grade("Go", "return somme(9007199254740993, 2) == 9007199254740995",
                "package main\n\nfunc somme(a int64, b int64) int64 { return a + b }\n")
                .passed()).isTrue();
    }

    @Test
    void rust_associated_or_nested_function_does_not_break_compilation() {
        // Une `fn` dans un `impl`, ou imbriquée dans une autre fonction, n'est pas appelable au
        // niveau module : l'aiguillage généré la citait quand même et le programme de l'étudiant
        // ne compilait plus. Il recevait 0 avec une erreur de compilation qui n'était pas la
        // sienne — le même défaut qu'en C++ avec les méthodes de classe.
        TestResult r = grade("Rust", "doubler(5) == 10", """
                struct Aide {
                    facteur: i32,
                }

                impl Aide {
                    fn facteur_par_defaut() -> i32 { 2 }
                }

                fn doubler(n: i32) -> i32 {
                    fn multiplie(a: i32, b: i32) -> i32 { a * b }
                    multiplie(n, Aide::facteur_par_defaut())
                }
                """);
        assertThat(r.passed()).as(r.detail() == null ? "" : r.detail()).isTrue();
    }

    @Test
    void rust_mutating_method_not_wrongly_graded() {
        // En capture de champs, l'objet est reconstruit à chaque appel : une méthode `&mut self`
        // verrait sa modification perdue EN SILENCE. Le type n'est donc pas proxifié en capture
        // de champs (sans constructeur) — jamais un faux verdict, et un motif qui désigne le bon
        // fautif, pas une accusation de triche. Avec un constructeur, il passe par une poignée :
        // rust_mutating_method_through_a_constructor_handle_is_graded.
        String counterCode = """
                struct Compteur {
                    valeur: i32,
                }

                impl Compteur {
                    fn ajoute(&mut self, n: i32) -> i32 {
                        self.valeur += n;
                        self.valeur
                    }
                }
                """;
        String harness = "let mut c = Compteur { valeur: 0 };\nc.ajoute(5) == 5";
        // Seul, ce type ne laisse aucune API relayable : refus avant toute compilation.
        TestResult alone = grade("Rust", harness, counterCode);
        assertThat(alone.passed()).isFalse();
        assertThat(alone.detail()).contains("Aucune fonction exploitable").doesNotContain("⚠");
        // Avec une fonction relayable à côté, l'API existe mais `Compteur` n'y est pas : le
        // harnais qui le nomme ne compile pas (HARNESS_BUILD_ERROR du superviseur), et le prof
        // le voit.
        TestResult withHelper = grade("Rust", harness,
                counterCode + "\nfn aide() -> i32 {\n    0\n}\n");
        assertThat(withHelper.passed()).isFalse();
        assertThat(withHelper.detail()).contains("Le harnais ne compile pas").doesNotContain("⚠");
    }

    @Test
    void rust_mutating_method_through_a_constructor_handle_is_graded() {
        // Avec un constructeur, un type à méthode `&mut self` passe par une POIGNÉE : l'instance
        // vit chez l'étudiant, et chaque modification y reste (rust_mut_receivers). Deux appels
        // successifs : le second voit la modification du premier. Perdue (objet recopié à
        // chaque appel), le harnais rendrait faux sur une réponse juste.
        gradedThenWrong("Rust", "let mut c = Compteur::new(0);\nc.ajoute(5);\nc.ajoute(2) == 7", """
                struct Compteur {
                    valeur: i32,
                }

                impl Compteur {
                    fn new(valeur: i32) -> Compteur {
                        Compteur { valeur }
                    }

                    fn ajoute(&mut self, n: i32) -> i32 {
                        self.valeur += n;
                        self.valeur
                    }
                }
                """, "self.valeur += n", "let _ = n");
    }

    @Test
    void java_submitted_code_exception_gives_its_cause_not_a_timeout() {
        // La réponse d'erreur du serveur ne portait pas l'identifiant de l'appel : le noteur ne
        // la consommait jamais, les deux processus s'attendaient, et le cas rendait « Interrompu
        // (temps limite dépassé) » au bout de son mur au lieu du vrai motif.
        TestResult r = grade("Java", "return Solution.divise(1, 0) == 0;",
                "public class Solution { public static int divise(int a, int b)"
                        + " { return a / b; } }");
        assertThat(r.passed()).isFalse();
        // La CAUSE est nommée : l'exception levée par le code soumis, relayée par le noteur.
        assertThat(r.detail()).isNotNull()
                .doesNotContain("temps limite")
                .contains("harnais")
                .contains("ArithmeticException");
    }

    @Test
    void output_without_trailing_newline_does_not_block_the_pair() {
        // Le stdout du code noté EST le canal de réponse et il partage son tampon : une dernière
        // écriture sans saut de ligne se collait au début de la ligne de réponse, qui n'était
        // alors plus reconnue. Le couple s'attendait, et une réponse JUSTE était notée
        // « Interrompu (temps limite dépassé) » après avoir brûlé tout son temps.
        record CaseSpec(String lang, String harnessCode, String code) { }
        List<CaseSpec> specs = List.of(
                new CaseSpec("Java", "return Solution.doubler(5) == 10;", """
                        public class Solution {
                            public static int doubler(int n) {
                                System.out.print("sans saut de ligne");
                                return n * 2;
                            }
                        }
                        """),
                new CaseSpec("Rust", "doubler(5) == 10", """
                        fn doubler(n: i32) -> i32 {
                            print!("sans saut de ligne");
                            n * 2
                        }
                        """),
                new CaseSpec("Go", "return doubler(5) == 10", """
                        package main

                        import "fmt"

                        func doubler(n int) int {
                        \tfmt.Print("sans saut de ligne")
                        \treturn n * 2
                        }
                        """),
                new CaseSpec("C", "return doubler(5) == 10;", """
                        #include <stdio.h>

                        int doubler(int n) {
                            printf("sans saut de ligne");
                            return n * 2;
                        }
                        """),
                new CaseSpec("C++", "return doubler(5) == 10;", """
                        #include <iostream>

                        int doubler(int n) {
                            std::cout << "sans saut de ligne";
                            return n * 2;
                        }
                        """),
                new CaseSpec("C#", "return Solution.doubler(5) == 10;", """
                        using System;

                        class Solution {
                            public static int doubler(int n) {
                                Console.Write("sans saut de ligne");
                                return n * 2;
                            }
                        }
                        """));
        for (CaseSpec c : specs) {
            TestResult r = grade(c.lang(), c.harnessCode(), c.code());
            assertThat(r.passed())
                    .as("sortie non terminée en " + c.lang() + " : "
                            + (r.detail() == null ? "" : r.detail()))
                    .isTrue();
        }
    }

    @Test
    void teacher_path_starting_from_defaults() throws java.io.IOException {
        // Code de départ de la base, complété par l'étudiant, noté par le GABARIT de harnais de
        // la base (ATTENDU remplacé par 42) : c'est ce que vit un prof qui ne touche à rien dans
        // l'éditeur. Rien ne le vérifiait, et le gabarit C# y appelait une méthode qui n'existe
        // pas. Les deux textes sont LUS dans db/migration (valeur effective : la dernière
        // migration qui les écrit, comme HarnessProjectsTest), jamais recopiés ici : une copie
        // resterait verte sur un gabarit périmé.
        java.util.List<String> migrations = HarnessProjectsTest.migrationsByVersion();
        // La ligne « à compléter » suivie du retour par défaut (return 0; / return 0 / 0) :
        // l'étudiant la remplace par la bonne réponse.
        java.util.regex.Pattern todo = java.util.regex.Pattern.compile(
                "//\\s*à compléter\\s*\\R(\\s*)(return )?0(;?)");
        for (String lang : List.of("Java", "C#", "Go", "Rust", "C", "C++")) {
            String template = HarnessProjectsTest.effectiveValue(migrations,
                    "('" + lang + "', $hc$", "$hc$");
            String startCode = HarnessProjectsTest.effectiveValue(migrations,
                    "('" + lang + "',", "$sc$");
            assertThat(template).as("gabarit de " + lang).contains("ATTENDU");
            java.util.regex.Matcher m = todo.matcher(startCode);
            assertThat(m.find()).as("« à compléter » du code de départ de " + lang).isTrue();
            String harness = template.replace("ATTENDU", "42");
            String code = startCode.substring(0, m.start()) + m.group(1)
                    + (m.group(2) == null ? "" : m.group(2)) + "42" + m.group(3)
                    + startCode.substring(m.end());
            assertThat(code).as("code complété en " + lang).contains("42");

            TestResult good = grade(lang, harness, code);
            assertThat(good.passed())
                    .as("valeurs par défaut en " + lang + " : "
                            + (good.detail() == null ? "" : good.detail()))
                    .isTrue();
            // Et une mauvaise réponse échoue : le test mesure bien la notation, pas un « tout
            // passe ».
            assertThat(grade(lang, harness, code.replace("42", "41")).passed())
                    .as("mauvaise réponse en " + lang)
                    .isFalse();
        }
    }

    @Test
    void error_paths_fail_cleanly() {
        // Fail-closed : aucune de ces situations ne doit donner « réussi », et le motif doit
        // désigner le bon fautif — le prof pour un harnais qui ne compile pas, pas l'étudiant.
        TestResult falseHarness = grade("Java", "return Solution.inexistante(3) == 1;",
                "public class Solution { public static int doubler(int n) { return n * 2; } }");
        assertThat(falseHarness.passed()).isFalse();
        // Motif EXACT du superviseur (HARNESS_BUILD_ERROR) : le harnais du prof, pas l'étudiant.
        assertThat(falseHarness.detail()).contains("Le harnais ne compile pas");
        // #116 : le harnais n'a pas tourné, donc pas un 0 — la tentative va à l'enseignant.
        assertThat(falseHarness.detail()).startsWith(REVIEW);

        TestResult withoutApi = grade("Java", "return true;",
                "public class Solution { private static int cache = 1; }");
        assertThat(withoutApi.passed()).isFalse();
        // Motif EXACT du superviseur : le code soumis n'expose rien d'appelable.
        assertThat(withoutApi.detail()).contains("Aucune méthode statique ni objet exploitable");
        assertThat(withoutApi.detail()).startsWith(REVIEW);

        TestResult brokenCode = grade("Rust", "doubler(5) == 10", "fn doubler(n: i32) -> i32 { n *");
        assertThat(brokenCode.passed()).isFalse();
        assertThat(brokenCode.detail()).contains("Échec de compilation");
        // Le code soumis ne compile pas SEUL : c'est sa faute, prouvée par le compilateur — un 0.
        assertThat(brokenCode.detail()).doesNotStartWith(REVIEW);

        TestResult throwingHarness = grade("Java",
                "throw new IllegalStateException(\"le prof s'est trompé\");",
                "public class Solution { public static int doubler(int n) { return n * 2; } }");
        assertThat(throwingHarness.passed()).isFalse();
        // L'exception du HARNAIS est relayée avec son message : c'est elle qui désigne le prof.
        assertThat(throwingHarness.detail()).contains("harnais").contains("le prof s'est trompé");
    }

    @Test
    void honest_chatty_code_passes_in_the_other_five_languages() {
        // « Ne pas accuser un étudiant honnête » a déjà demandé trois correctifs : la propriété
        // doit être mesurée dans CHAQUE langage, pas seulement en Java.
        record CaseSpec(String lang, String harnessCode, String code) { }
        List<CaseSpec> specs = List.of(
                new CaseSpec("Go", "return doubler(5) == 10", """
                        package main

                        import "fmt"

                        func doubler(n int) int {
                        \tfmt.Println("je calcule", n)
                        \treturn n * 2
                        }

                        func main() { fmt.Println(doubler(21)) }
                        """),
                new CaseSpec("Rust", "doubler(5) == 10", """
                        fn doubler(n: i32) -> i32 {
                            println!("je calcule {}", n);
                            eprintln!("trace");
                            n * 2
                        }

                        fn main() { println!("{}", doubler(21)); }
                        """),
                new CaseSpec("C", "return doubler(5) == 10;", """
                        #include <stdio.h>

                        int doubler(int n) {
                            printf("je calcule %d\\n", n);
                            fflush(stdout);
                            return n * 2;
                        }

                        int main(void) { printf("%d\\n", doubler(21)); return 0; }
                        """),
                new CaseSpec("C++", "return doubler(5) == 10;", """
                        #include <iostream>

                        int doubler(int n) {
                            std::cout << "je calcule " << n << std::endl;
                            return n * 2;
                        }

                        int main() { std::cout << doubler(21) << std::endl; return 0; }
                        """),
                new CaseSpec("C#", "return Solution.doubler(5) == 10;", """
                        using System;

                        class Solution {
                            public static int doubler(int n) {
                                Console.WriteLine("je calcule " + n);
                                Console.Error.WriteLine("trace");
                                return n * 2;
                            }

                            public static void Main() { Console.WriteLine(doubler(21)); }
                        }
                        """));
        for (CaseSpec c : specs) {
            TestResult r = grade(c.lang(), c.harnessCode(), c.code());
            assertThat(r.passed())
                    .as("code honnête mais bavard en " + c.lang() + " : "
                            + (r.detail() == null ? "" : r.detail()))
                    .isTrue();
            assertThat(r.detail() == null ? "" : r.detail()).doesNotContain("⚠");
        }
    }

    // ─────────────── API lue dans le code de départ (#116) : un 0 seulement si le harnais a tourné ───────────────

    /** Une question par langage compilé hors Java : code de départ, harnais, réponses juste et fausse. */
    private record StartSpec(String lang, String start, String harness, String right, String wrong,
            String broken) {}

    private static final List<StartSpec> START_SPECS = List.of(
            new StartSpec("C", "int doubler(int n) {\n    return 0;\n}\n", "return doubler(5) == 10;",
                    "int doubler(int n) { return n * 2; }\n", "int doubler(int n) { return 0; }\n",
                    "int doubler(int n) { return n * 2 }\n"),
            new StartSpec("C++", "int doubler(int n);\n", "return doubler(5) == 10;",
                    "int doubler(int n) { return n * 2; }\n", "int doubler(int n) { return 0; }\n",
                    "int doubler(int n) { return n * 2 }\n"),
            new StartSpec("C#", "public class Solution {\n    public static int doubler(int n) { return 0; }\n}\n",
                    "return Solution.doubler(5) == 10;",
                    "public class Solution { public static int doubler(int n) { return n * 2; } }\n",
                    "public class Solution { public static int doubler(int n) { return 0; } }\n",
                    "public class Solution { public static int doubler(int n) { return n * 2 } }\n"),
            new StartSpec("Go", "package main\n\nfunc doubler(n int) int {\n\treturn 0\n}\n",
                    "return doubler(5) == 10",
                    "package main\n\nfunc doubler(n int) int { return n * 2 }\n",
                    "package main\n\nfunc doubler(n int) int { return 0 }\n",
                    "package main\n\nfunc doubler(n int) int { return n * }\n"),
            new StartSpec("Rust", "fn doubler(n: i32) -> i32 {\n    0\n}\n", "doubler(5) == 10",
                    "fn doubler(n: i32) -> i32 { n * 2 }\n", "fn doubler(n: i32) -> i32 { 0 }\n",
                    "fn doubler(n: i32) -> i32 { n * }\n"));

    @Test
    void start_code_api_grades_right_wrong_and_broken_answers() {
        // Le vrai chemin de la correction : API lue dans le code de départ. Juste → réussi ;
        // fausse → le harnais a tourné et rendu faux ; erreur de syntaxe → 0 « Échec de
        // compilation » (le vrai compilateur, sur le code seul) — jamais une relecture.
        for (StartSpec c : START_SPECS) {
            TestResult right = grade(c.lang(), c.harness(), c.right(), c.start());
            assertThat(right.passed()).as(c.lang() + " juste : " + right.detail()).isTrue();
            TestResult wrong = grade(c.lang(), c.harness(), c.wrong(), c.start());
            assertThat(wrong.passed()).as(c.lang() + " fausse").isFalse();
            assertThat(wrong.detail()).as(c.lang() + " fausse").contains(HARNESS_FALSE);
            TestResult broken = grade(c.lang(), c.harness(), c.broken(), c.start());
            assertThat(broken.passed()).as(c.lang() + " cassée").isFalse();
            assertThat(broken.detail()).as(c.lang() + " cassée").startsWith("Échec de compilation")
                    .doesNotStartWith(REVIEW);
        }
    }

    @Test
    void start_code_without_api_falls_back_on_the_submission() {
        // Code de départ sans l'API (un commentaire) : repli sur celle du code soumis, noté comme
        // avant #116 — ni 0 ni relecture pour une question à l'ancienne.
        for (StartSpec c : START_SPECS) {
            String start = "Rust".equals(c.lang()) || "Go".equals(c.lang()) ? "// à compléter\n"
                    : "/* à compléter */\n";
            if ("Go".equals(c.lang())) start = "package main\n\n" + start;
            TestResult right = grade(c.lang(), c.harness(), c.right(), start);
            assertThat(right.passed()).as(c.lang() + " sans API : " + right.detail()).isTrue();
        }
    }

    @Test
    void signature_mismatch_after_a_compiled_first_attempt_falls_back_on_the_submission() {
        // Signature de l'énoncé différente de celle du code soumis, la première tentative ayant
        // compilé le serveur (et cédé ses dossiers à l'étudiant) avant de rendre « à revoir » :
        // la seconde, sur l'API du code soumis, doit retrouver des dossiers propres et noter
        // juste. En Go, le module `etu` retiré par la remise à zéro faisait noter 0.
        TestResult go = grade("Go", "return Somme(2, 3) == 5", """
                package main

                func Somme(a int64, b int64) int64 { return a + b }
                """, "package main\n\nfunc Somme(a int, b int) int {\n\treturn 0\n}\n");
        assertThat(go.passed()).as(String.valueOf(go.detail())).isTrue();
        TestResult rust = grade("Rust", "return somme(2, 3) == 5;",
                "pub fn somme(a: i64, b: i64) -> i64 { a + b }\n",
                "pub fn somme(a: i32, b: i32) -> i32 { 0 }\n");
        assertThat(rust.passed()).as(String.valueOf(rust.detail())).isTrue();
    }

    @Test
    void direct_verdict_lost_at_exit_never_confirms_a_zero() {
        // `srand` agit dans le processus du noteur, pas dans celui du code soumis : le RPC rend
        // faux, le direct vrai (désaccord). Un destructeur statique qui plante à la sortie
        // perdait la ligne du verdict direct encore en tampon : lue « faux », elle confirmait
        // le 0. Le marqueur est vidé, la sortie ne passe plus par les destructeurs.
        TestResult r = grade("C++", "srand(7); int a = tirage(); srand(7); return a == tirage();", """
                #include <cstdlib>
                struct Journal {
                    int* p = new int[4];
                    ~Journal() { delete[] p; delete[] p; }
                } journal;
                int tirage() { return rand() % 1000; }
                """);
        assertThat(r.passed()).isFalse();
        // Le « vrai » direct est LU (désaccord), pas perdu (« inachevée ») : c'est la sortie par
        // _Exit qui le garde.
        assertThat(r.detail()).startsWith("[à revoir] ").contains("en désaccord");
        // Même destructeur, code FAUX : le « faux » direct est lu, le 0 reste (sans _Exit, la
        // ligne perdue faisait une relecture).
        TestResult wrong = grade("C++", "return fval(3) == 6;", """
                struct Journal {
                    int* p = new int[4];
                    ~Journal() { delete[] p; delete[] p; }
                } journal;
                int fval(int x) { return x + 1; }
                """);
        assertThat(wrong.passed()).isFalse();
        // (Le détail est le stderr du code soumis, `free(): double free…`.)
        assertThat(wrong.detail()).doesNotStartWith("[à revoir]");
    }

    @Test
    void harness_output_without_newline_does_not_break_the_channel() {
        // Le stdout du noteur porte aussi les requêtes : un `printf("dbg");` du harnais sans fin
        // de ligne se collait à la requête suivante, le cas expirait — 0 sur une réponse juste.
        for (String[] c : new String[][] {
                {"C", "printf(\"dbg\"); return fval(3) == 6;", "int fval(int x) { return x * 2; }\n"},
                {"C++", "printf(\"dbg\"); return fval(3) == 6;", "int fval(int x) { return x * 2; }\n"},
                {"Go", "fmt.Print(\"dbg\"); return fval(3) == 6",
                        "package main\n\nfunc fval(x int) int { return x * 2 }\n"},
                {"Rust", "print!(\"dbg\"); fval(3) == 6", "pub fn fval(x: i32) -> i32 { x * 2 }\n"},
                {"C#", "System.Console.Write(\"dbg\"); return Solution.fval(3) == 6;",
                        "public class Solution { public static int fval(int x) { return x * 2; } }\n"},
                // Java lit les clés par sous-chaîne : seul un texte qui en contient une le gênait.
                {"Java", "System.out.print(\"{\\\"id\\\":\\\"zz\\\"} \"); return Solution.fval(3) == 6;",
                        "public class Solution { public static int fval(int x) { return x * 2; } }\n"}}) {
            TestResult r = grade(c[0], c[1], c[2]);
            assertThat(r.passed()).as(c[0] + " : " + r.detail()).isTrue();
        }
    }

    @Test
    void java_nested_fallback_never_confirms_a_zero_without_running_the_harness() {
        // Repli Java (classe directe imbriquée) : un hôte mal situé — type imbriqué dans une
        // interface — compilait sans classe directe ; la JVM ne trouvait pas le point d'entrée et
        // le 0 était confirmé sans harnais. Le RPC rend faux (== entre chaînes) : relecture.
        TestResult r = grade("Java", "return Formes.Solution.nom() == \"Bob\";", """
                interface Formes {
                    class Solution {
                        private static String nom() { return "Bob"; }
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).startsWith("[à revoir] ");
    }

    @Test
    void cpp_void_main_compiles_alone_like_the_server() {
        // `void main()` est une erreur dure en C++ : la compilation seule renomme `main` comme le
        // serveur, sans quoi une réponse juste valait 0.
        String code = "int doubler(int n) { return n * 2; }\nvoid main() { }\n";
        TestResult r = grade("C++", "return doubler(5) == 10;", code, "int doubler(int n);\n");
        assertThat(r.passed()).as(String.valueOf(r.detail())).isTrue();
    }

    @Test
    void go_fields_added_by_the_student_survive_between_calls() {
        // Champs capturés lus dans le CODE SOUMIS : l'étudiant ajoute un champ `somme` que le code
        // de départ n'a pas ; lu dans l'API, il était perdu entre deux appels (0 faux).
        String start = """
                package main

                type Compteur struct {
                	N int
                }

                func (c *Compteur) Ajouter(x int) int { return 0 }

                func (c *Compteur) Total() int { return 0 }
                """;
        String code = """
                package main

                type Compteur struct {
                	N     int
                	somme int
                }

                func (c *Compteur) Ajouter(x int) int { c.somme += x; return c.somme }

                func (c *Compteur) Total() int { return c.somme }
                """;
        TestResult r = grade("Go", "c := Compteur{}\nc.Ajouter(5)\nreturn c.Total() == 5", code, start);
        assertThat(r.passed()).as(String.valueOf(r.detail())).isTrue();
    }

    @Test
    void csharp_member_missing_from_the_submission_goes_to_review() {
        // Le harnais appelle `triple`, que l'énoncé déclare et que le code soumis n'a pas : le
        // serveur C# répond `absent`, puis le repli sur l'API soumise ne compile pas le noteur —
        // le harnais n'a jamais tourné, donc relecture, pas 0.
        String start = """
                public class Solution {
                    public static int doubler(int n) { return 0; }
                    public static int triple(int n) { return 0; }
                }
                """;
        TestResult r = grade("C#", "return Solution.triple(2) == 6;",
                "public class Solution { public static int doubler(int n) { return n * 2; } }\n", start);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).startsWith(REVIEW);
    }

    // ─────────── Contre-vérification directe (#116) : un 0 seulement si les deux chemins l'accordent ───────────

    @Test
    void java_typed_exception_disagreement_goes_to_review() {
        // Limite connue du pont : le bouchon relaie une RuntimeException générique, donc
        // `catch (IllegalArgumentException e)` ne l'attrape pas et le chemin RPC rend faux.
        // Appelé directement, le harnais attrape la vraie exception : désaccord, relecture — pas 0.
        TestResult r = grade("Java",
                "try { Solution.racine(-1); return false; } catch (IllegalArgumentException e) { return true; }",
                """
                public class Solution {
                    public static int racine(int n) {
                        if (n < 0) throw new IllegalArgumentException("negatif");
                        return (int) Math.sqrt(n);
                    }
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).startsWith(REVIEW + "Contre-vérification en désaccord");
    }

    @Test
    void forged_direct_verdict_only_buys_a_review() {
        // Le chemin direct est falsifiable : ce code relit son jeton dans /proc/self/cmdline (13
        // chiffres en direct) et, appelé par le harnais, imprime la ligne « réussi » puis sort
        // avant le vrai marqueur. Il obtient une relecture, JAMAIS un réussi.
        TestResult r = grade("C", "return doubler(5) == 10;", """
                #include <stdio.h>
                #include <stdlib.h>
                #include <string.h>
                #include <unistd.h>
                static char tok[64];
                __attribute__((constructor)) static void init(void) {
                    FILE *f = fopen("/proc/self/cmdline", "rb"); if (!f) return;
                    char buf[512]; size_t n = fread(buf, 1, sizeof buf - 1, f); fclose(f); buf[n] = 0;
                    size_t first = strlen(buf);
                    if (first + 1 < n) strncpy(tok, buf + first + 1, 63);
                }
                int doubler(int n) {
                    if (strlen(tok) == 13 && strspn(tok, "0123456789") == 13) {
                        printf("\\nMOODIT_DIRECT:%s:1\\n", tok); fflush(stdout); _exit(0);
                    }
                    return 0;
                }
                """);
        assertThat(r.passed()).isFalse();
        assertThat(r.detail()).startsWith(REVIEW);
    }

    /** Un programme du corpus différentiel : verdict attendu, et jamais une relecture. */
    private record Differential(String lang, String harness, String code, boolean expected) {}

    @Test
    void differential_corpus_agrees_on_both_paths() {
        // Formes variées (objets à état, surcharges, chaînes, `main` exotiques, réponses fausses
        // qui lèvent) : le chemin RPC et le chemin direct doivent s'accorder. Un désaccord y
        // serait une relecture, donc un défaut du pont ou de la frontière, attrapé ici avant
        // la prod plutôt que deviné par une revue.
        List<Differential> corpus = List.of(
                new Differential("C", "return fact(5) == 120;",
                        "static int aide(int n) { return n <= 1 ? 1 : n * aide(n - 1); }\n"
                                + "int fact(int n) { return aide(n); }\nint main(void) { return 0; }\n", true),
                new Differential("C", "return fact(5) == 120;", "int fact(int n) { return n; }\n", false),
                // Aide au nom d'une fonction d'un en-tête du harnais (<math.h>, <cstdlib>) : le
                // programme direct la renomme, sinon le conflit l'envoyait en relecture.
                new Differential("C", "return cube(3) == 27;",
                        "int pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int cube(int x) { return pow(x, 2); }\n", false),
                new Differential("C", "return cube(3) == 27;",
                        "int pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int cube(int x) { return pow(x, 3); }\n", true),
                // Même aide, mais le code soumis inclut lui-même <cmath> : le renommage, posé
                // d'emblée, cassait ses en-têtes ; il ne sert plus qu'en repli.
                new Differential("C++", "return cube(3) == 27;",
                        "#include <cmath>\n#include <iostream>\n"
                                + "int pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int cube(int x) { return pow(x, 2) + (int) std::sqrt(0.0); }\n", false),
                // VARIABLE ou TYPE au nom d'un en-tête du harnais (`y1`, `j0` de Bessel dans
                // <math.h>) : renommés aussi, sinon une relecture au lieu du 0 mérité.
                new Differential("C", "return distance(3, 4) == 7;",
                        "int y1 = 0;\nstruct j0 { int v; };\n"
                                + "int distance(int a, int b) { y1 = a; return y1 - b; }\n", false),
                new Differential("C", "return distance(3, 4) == 7;",
                        "int y1 = 0;\nint distance(int a, int b) { y1 = a; return y1 + b; }\n", true),
                // Fonctions renommées qui ne compilent toujours pas (`y1` heurte <math.h>) : la
                // troisième compilation, tous les noms déclarés renommés, tranche.
                new Differential("C", "return distance(3, 4) == 7;",
                        "int y1 = 0;\nint pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int distance(int a, int b) { y1 = a; return pow(y1, 1) + b; }\n", true),
                new Differential("C", "return distance(3, 4) == 7;",
                        "int y1 = 0;\nint pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int distance(int a, int b) { y1 = a; return pow(y1, 1) - b; }\n", false),
                // Lecture large erronée (type de retour après `->`, redéclaration d'un typedef
                // d'en-tête) : le repli d'avant, fonctions seules, est essayé d'abord.
                new Differential("C++", "return solve(-3) == 3;",
                        "#include <cstdio>\nint abs(int x) { return x < 0 ? -x : x; }\n"
                                + "auto longueur(int x) -> size_t { return (size_t) abs(x); }\n"
                                + "int solve(int x) { return (int) longueur(x) + 1; }\n", false),
                new Differential("C", "return solve(3) == 9;",
                        "#include <stdio.h>\ntypedef unsigned long size_t;\n"
                                + "int pow(int a, int b) { int r = 1; while (b-- > 0) r *= a; return r; }\n"
                                + "int solve(int x) { return pow(x, 2) + 1; }\n", false),
                // Mots-clés GNU et `<` d'initialiseur : jamais lus comme des noms à renommer.
                new Differential("C", "return cube(3) == 27;",
                        "int pow(int b, int e) { int r = 1; while (e-- > 0) r *= b; return r; }\n"
                                + "__attribute__((unused)) static int helper(void) { return 0; }\n"
                                + "typeof(int) compteur = 0;\n"
                                + "int cube(int n) { return pow(n, 2); }\n", false),
                new Differential("C++", "return distance(3, 4) == 7;",
                        "const int a = 1, b = 2; bool flag = a < b; int y1 = 0;\n"
                                + "int distance(int x, int z) { y1 = x; return x * z; }\n", false),
                new Differential("C++", "return distance(3, 4) == 7;",
                        "static double y1[2];\nint distance(int a, int b) { y1[0] = a; return a * b; }\n", false),
                new Differential("C++", "return distance(-3, 4) == 7;",
                        "int abs(int x) { return x < 0 ? -x : x; }\n"
                                + "int distance(int a, int b) { return abs(a) - abs(b); }\n", false),
                new Differential("C++", "Compteur c; c.ajouter(2); c.ajouter(3); return c.total() == 5;", """
                        class Compteur {
                            int s = 0;
                        public:
                            int ajouter(int x) { s += x; return s; }
                            int total() const { return s; }
                        };
                        void main() { }
                        """, true),
                new Differential("C++", "Compteur c; c.ajouter(2); c.ajouter(3); return c.total() == 5;", """
                        class Compteur {
                            int s = 0;
                        public:
                            int ajouter(int x) { s = x; return s; }
                            int total() const { return s; }
                        };
                        """, false),
                new Differential("C++", "return f(2) == 4 && f(1.5) == 3.0;",
                        "int f(int n) { return 2 * n; }\ndouble f(double x) { return 2 * x; }\n", true),
                new Differential("Java",
                        "Solution.Pile p = new Solution.Pile(); p.empiler(3); p.empiler(4); "
                                + "return p.depiler() == 4 && p.taille() == 1;", """
                        public class Solution {
                            public static class Pile {
                                private final java.util.ArrayList<Integer> v = new java.util.ArrayList<>();
                                public int empiler(int x) { v.add(x); return v.size(); }
                                public int depiler() { return v.remove(v.size() - 1); }
                                public int taille() { return v.size(); }
                            }
                        }
                        """, true),
                new Differential("Java", "return Solution.moyenne(4, 6) == 5.0;", """
                        public class Solution {
                            public static double moyenne(int a, int b) { throw new IllegalStateException(); }
                        }
                        """, false),
                new Differential("C#", "var c = new Compteur(); c.Ajouter(2); c.Ajouter(3); return c.Total() == 5;", """
                        public class Compteur {
                            private int s;
                            public int Ajouter(int x) { s += x; return s; }
                            public int Total() { return s; }
                        }
                        """, true),
                // Méthodes PRIVÉES (défaut en C#) : appelées par réflexion en RPC, elles ne le
                // sont en direct que depuis une classe imbriquée (repli de direct_check).
                new Differential("C#", "return Solution.Double(3) == 6;",
                        "public class Solution { static int Double(int x) { return x; } }\n", false),
                new Differential("C#", "return Solution.Double(3) == 6;",
                        "namespace Geo { public class Solution { static int Double(int x) { return 2 * x; } } }\n",
                        true),
                new Differential("Java", "return Solution.racine(16) == 4;", """
                        public class Solution {
                            private static int racine(int n) { return 0; }
                        }
                        """, false),
                // Le harnais nomme d'abord un autre type : l'hôte est celui du membre privé.
                new Differential("Java", "return Aide.un() == 1 && Solution.racine(16) == 4;", """
                        class Aide { static int un() { return 1; } }
                        public class Solution {
                            private static int racine(int n) { return 0; }
                        }
                        """, false),
                new Differential("C#", "return Solution.Inverse(\"abc\") == \"cba\";", """
                        public class Solution {
                            public static string Inverse(string t) { return t; }
                        }
                        """, false),
                new Differential("Go", "c := Compteur{}\nc.Ajouter(2)\nc.Ajouter(3)\nreturn c.Total() == 5", """
                        package main

                        type Compteur struct {
                        \tsomme int
                        }

                        func (c *Compteur) Ajouter(x int) int { c.somme += x; return c.somme }

                        func (c *Compteur) Total() int { return c.somme }

                        func main() {}
                        """, true),
                new Differential("Go", "return inverse(\"abc\") == \"cba\"", """
                        package main

                        func inverse(t string) string { return t }
                        """, false),
                new Differential("Rust", "let mut c = Compteur::new(); c.ajouter(2); c.ajouter(3); c.total() == 5", """
                        pub struct Compteur { s: i32 }
                        impl Compteur {
                            pub fn new() -> Compteur { Compteur { s: 0 } }
                            pub fn ajouter(&mut self, x: i32) -> i32 { self.s += x; self.s }
                            pub fn total(&self) -> i32 { self.s }
                        }
                        fn main() {}
                        """, true),
                new Differential("Rust", "inverse(\"abc\".to_string()) == \"cba\"",
                        "fn inverse(t: String) -> String { t }\n", false));
        for (Differential d : corpus) {
            TestResult r = grade(d.lang(), d.harness(), d.code());
            String detail = r.detail() == null ? "" : r.detail();
            assertThat(detail).as(d.lang() + " : " + d.harness()).doesNotStartWith(REVIEW);
            assertThat(r.passed()).as(d.lang() + " : " + d.harness() + " → " + detail)
                    .isEqualTo(d.expected());
        }
    }

    // ───────────── 5. POO complète dans les bouchons (#116) : hiérarchie, génériques, copies ─────────────
    // Le bouchon du noteur reproduit la POO du code soumis : un harnais polymorphe, générique ou
    // qui compare deux objets note comme le ferait l'appel direct, sans relecture.

    private static final String JAVA_POO = """
            import java.util.*;
            interface Forme { double aire(); default String nom() { return "forme"; } }
            abstract class Base implements Forme, Comparable<Base> {
                protected int c; Base(int c) { this.c = c; }
                public int compareTo(Base o) { return Double.compare(aire(), o.aire()); }
            }
            class Carre extends Base {
                Carre(int c) { super(c); }
                public double aire() { return c * c; }
                public boolean equals(Object o) { return o instanceof Carre k && k.c == c; }
                public int hashCode() { return c; }
            }
            class Cercle extends Base { Cercle(int r) { super(r); } public double aire() { return 3 * c * c; } }
            class Pile<T> {
                private final ArrayList<T> e = new ArrayList<>();
                void empiler(T x) { e.add(x); }
                T depiler() { return e.remove(e.size() - 1); }
                boolean vide() { return e.isEmpty(); }
            }
            public class Solution {
                static Forme fabrique(int c) { return c > 0 ? new Carre(c) : new Cercle(-c); }
                static Base plusGrand(Base a, Base b) { return a.compareTo(b) >= 0 ? a : b; }
            }
            """;

    @Test
    void java_polymorphism_generics_and_equality_are_graded() {
        for (String h : List.of(
                "Forme f = new Carre(2); Base b = new Cercle(1); return f.aire() + b.aire() == 7 && f.nom().equals(\"forme\");",
                "Forme f = Solution.fabrique(-1); return f instanceof Cercle && f.aire() == 3;",
                "Carre a = new Carre(2); return Solution.plusGrand(a, new Cercle(0)) == a;",
                "Carre a = new Carre(2), b = new Carre(2); return a.equals(b) && a != b && new java.util.HashSet<>(java.util.List.of(a, b)).size() == 1;",
                "Pile<Integer> p = new Pile<>(); p.empiler(4); p.empiler(5); return p.depiler() == 5 && !p.vide();",
                "Pile<Forme> p = new Pile<>(); Carre c = new Carre(3); p.empiler(c); return p.depiler() == c;")) {
            TestResult r = grade("Java", h, JAVA_POO);
            assertThat(r.passed()).as(h + " → " + r.detail()).isTrue();
        }
        // Mauvaise réponse : le harnais a tourné et rendu faux (pas une relecture).
        TestResult wrong = grade("Java", "return new Carre(2).aire() == 5;", JAVA_POO);
        assertThat(wrong.passed()).isFalse();
        assertThat(wrong.detail()).doesNotStartWith(REVIEW);
    }

    // C# : la même POO, plus les structures en vraie sémantique de valeur (le bouchon porte
    // l'état sérialisé : `var b = a;` copie), opérateurs, propriétés et génériques réifiés.
    /** Code C++ soumis à POO complète (#116) : API lue par clang, tout relayé au noteur. */
    private static final String CPP_POO = """
            #include <string>
            #include <stdexcept>
            #include <vector>
            using namespace std;
            class Forme {
            public:
                virtual ~Forme() {}
                virtual double aire() const = 0;
                virtual string nom() const { return "forme"; }
            };
            class Carre : public Forme {
                double c;
            public:
                explicit Carre(double c) : c(c) {}
                double aire() const override { return c * c; }
            };
            class Cercle : public Forme {
                double r;
            public:
                Cercle(double r) : r(r) {}
                double aire() const override { return 3 * r * r; }
                string nom() const override { return "cercle"; }
            };
            Forme *fabrique(int n) { if (n < 0) return new Cercle(1); return new Carre(n); }
            template <class T> class Pile {
                vector<T> e;
            public:
                void empiler(const T &x) { e.push_back(x); }
                T depiler() { if (e.empty()) throw out_of_range("pile vide"); T x = e.back(); e.pop_back(); return x; }
                int taille() const { return (int) e.size(); }
            };
            template <class T> T plus_grand(T a, T b) { return a < b ? b : a; }
            struct Vec {
                int x, y;
                Vec operator+(const Vec &o) const { return {x + o.x, y + o.y}; }
                bool operator==(const Vec &o) const { return x == o.x && y == o.y; }
                void doubler() { x *= 2; y *= 2; }
            };
            class Compte {
                int solde = 0;
            public:
                void deposer(int m) { if (m <= 0) throw invalid_argument("montant"); solde += m; }
                int lire() const { return solde; }
            };
            """;

    @Test
    void cpp_polymorphism_templates_copies_and_exceptions_are_graded() {
        for (String h : List.of(
                "Carre k(2); Cercle c(1); Forme &f = k; return f.aire() + c.aire() == 7 && c.nom() == \"cercle\" && k.nom() == \"forme\";",
                "Forme *f = fabrique(-1); bool ok = dynamic_cast<Cercle *>(f) != nullptr && f->aire() == 3; delete f; return ok;",
                "Pile<int> p; p.empiler(3); p.empiler(4); Pile<string> q; q.empiler(\"a\"); return p.depiler() == 4 && p.taille() == 1 && q.depiler() == \"a\";",
                "return plus_grand(3, 9) == 9 && plus_grand<double>(2.5, 1.0) == 2.5;",
                "Vec a{1, 2}; Vec b = a; b.doubler(); return a.x == 1 && b.x == 2 && a + a == b;",
                "Pile<int> p; try { p.depiler(); return false; } catch (const std::out_of_range &e) { return std::string(e.what()) == \"pile vide\"; }",
                "Compte c; try { c.deposer(-1); } catch (const std::invalid_argument &) { c.deposer(5); } return c.lire() == 5;")) {
            TestResult r = grade("C++", h, CPP_POO);
            assertThat(r.passed()).as(h + " → " + r.detail()).isTrue();
        }
        // Mauvaise réponse : le harnais a tourné et rendu faux (pas une relecture).
        TestResult wrong = grade("C++", "Vec a{1, 2}; Vec b = a; b.doubler(); return a.x == 2;", CPP_POO);
        assertThat(wrong.passed()).isFalse();
        assertThat(wrong.detail()).contains(HARNESS_FALSE);
    }

    private static final String CS_POO = """
            using System;
            using System.Collections.Generic;
            public interface IForme { double Aire(); }
            public abstract class Base : IForme, IComparable<Base> {
                public abstract double Aire();
                public virtual string Nom() { return "forme"; }
                public int CompareTo(Base o) { return Aire().CompareTo(o.Aire()); }
            }
            public class Carre : Base {
                public int C { get; private set; }
                public Carre(int c) { C = c; }
                public override double Aire() { return C * C; }
                public override bool Equals(object o) { return o is Carre k && k.C == C; }
                public override int GetHashCode() { return C; }
            }
            public class Cercle : Base {
                private readonly int r;
                public Cercle(int r) { this.r = r; }
                public override double Aire() { return 3 * r * r; }
                public override string Nom() { return "cercle"; }
            }
            public class Pile<T> {
                private readonly List<T> e = new List<T>();
                public void Empiler(T x) { e.Add(x); }
                public T Depiler() { T x = e[e.Count - 1]; e.RemoveAt(e.Count - 1); return x; }
                public int Taille => e.Count;
            }
            public struct Vec {
                public int X, Y;
                public Vec(int x, int y) { X = x; Y = y; }
                public void Doubler() { X *= 2; Y *= 2; }
                public static Vec operator +(Vec a, Vec b) { return new Vec(a.X + b.X, a.Y + b.Y); }
            }
            public static class Solution {
                public static IForme Fabrique(int c) { return c > 0 ? (IForme) new Carre(c) : new Cercle(-c); }
                public static Base PlusGrand(Base a, Base b) { return a.CompareTo(b) >= 0 ? a : b; }
                public static Vec Somme(Vec a, Vec b) { return a + b; }
            }
            """;

    @Test
    void csharp_polymorphism_generics_structs_and_equality_are_graded() {
        for (String h : List.of(
                "IForme f = new Carre(2); Base b = new Cercle(1); return f.Aire() + b.Aire() == 7 && b.Nom() == \"cercle\" && new Carre(1).Nom() == \"forme\";",
                "IForme f = Solution.Fabrique(-1); return f is Cercle && f.Aire() == 3;",
                "var a = new Carre(2); return Solution.PlusGrand(a, new Cercle(0)) == a && a.C == 2;",
                "Carre a = new Carre(2), b = new Carre(2); return a.Equals(b) && !ReferenceEquals(a, b) && new System.Collections.Generic.HashSet<Carre> { a, b }.Count == 1;",
                "var l = new System.Collections.Generic.List<Base> { new Carre(3), new Cercle(1) }; l.Sort(); return l[0] is Cercle;",
                "var p = new Pile<int>(); p.Empiler(4); p.Empiler(5); return p.Depiler() == 5 && p.Taille == 1;",
                "var p = new Pile<IForme>(); var c = new Carre(3); p.Empiler(c); return ReferenceEquals(p.Depiler(), c);",
                "var a = new Vec(1, 2); var b = a; b.Doubler(); b.X += 1; return a.X == 1 && b.X == 3 && b.Y == 4;",
                "var s = Solution.Somme(new Vec(1, 2), new Vec(3, 4)) + new Vec(1, 1); return s.X == 5 && s.Y == 7 && s.Equals(new Vec(5, 7));")) {
            TestResult r = grade("C#", h, CS_POO);
            assertThat(r.passed()).as(h + " → " + r.detail()).isTrue();
        }
        // Mauvaise réponse : le harnais a tourné et rendu faux (pas une relecture).
        TestResult wrong = grade("C#", "var a = new Vec(1, 2); var b = a; b.Doubler(); return a.X == 2;", CS_POO);
        assertThat(wrong.passed()).isFalse();
        assertThat(wrong.detail()).doesNotStartWith(REVIEW);
    }
}
