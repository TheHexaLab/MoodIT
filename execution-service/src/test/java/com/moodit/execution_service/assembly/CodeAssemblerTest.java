package com.moodit.execution_service.assembly;

import com.moodit.execution_service.sandbox.RunnerExec;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

/**
 * Tests unitaires de l'assemblage par langage (aucun conteneur requis) : on vérifie la STRUCTURE du
 * programme assemblé — runtime du runner (mode exec), fichiers, présence du code étudiant, du harnais, et surtout
 * du NONCE anti-triche, ainsi que les astuces par langage (mandataires RPC, alias). Les langages
 * compilés n'y passent plus (#116) : l'assembleur les refuse, ils sont notés par DockerEvaluator.
 */
class CodeAssemblerTest {

    // Dossier vendor bidon : les langages assemblés ici (python/js/ts/php/bash/json/sql) ne le
    // lisent pas. Seuls HTML, JSX et TSX chargent un bundle : le test JSX
    // (jsx_isolates_render_and_keeps_nonce_out_of_student_reach) fournit son propre dossier
    // vendor ; HTML n'est pas couvert par ces tests unitaires.
    private final CodeAssembler assembler = new CodeAssembler("/nonexistent-vendor");

    private String onlyFileContent(CodeAssembler.Assembled a) {
        assertThat(a.files()).hasSize(1);
        return a.files().get(0).content();
    }

    @Test
    void python_isolates_student_in_a_separate_process_via_rpc() {
        var a = assembler.assemble("Python", "def solution():\n    return 5",
                "return solution() == 5", "MOODIT_OK_deadbeef");
        assertThat(a.runtime()).isEqualTo("python");
        // Deux fichiers : le NOTEUR (grader.py, en 1er = point d'entrée) et le SERVEUR étudiant.
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("grader.py", "student_server.py");
        String grader = a.files().get(0).content();
        String server = a.files().get(1).content();
        // Le harnais + le nonce sont dans le NOTEUR ; le code étudiant dans le SERVEUR (isolé).
        assertThat(grader)
                .contains("return solution() == 5")     // harnais du prof, inchangé
                .contains("__moodit_harness")
                .contains("MOODIT_OK_deadbeef")         // nonce émis par le noteur (sûr)
                .contains("def solution(*a):")          // proxy RPC injecté pour « solution »
                .contains("os.remove('grader.py')");    // auto-suppression (hors de portée du serveur)
        assertThat(server)
                .contains("def solution()")             // vrai code étudiant, côté serveur
                .doesNotContain("MOODIT_OK_deadbeef");  // AUCUN nonce côté étudiant → plus de résiduel
    }

    /**
     * Invariant de sécurité du modèle RPC (langages interprétés) : le NOTEUR (1er fichier) porte le
     * harnais + le nonce ; le SERVEUR (2e fichier) porte le code étudiant SANS le nonce. C'est ce qui
     * ferme le résiduel (le code étudiant, isolé, n'a aucun secret à extraire).
     */
    private void assertRpcIsolation(CodeAssembler.Assembled a, String harnessMarker,
            String studentMarker, String nonce) {
        assertThat(a.files().size()).isGreaterThanOrEqualTo(2);
        String grader = a.files().get(0).content();
        String server = a.files().get(1).content();
        assertThat(grader).contains(harnessMarker).contains(nonce);       // harnais inchangé + nonce, côté noteur
        assertThat(server).contains(studentMarker).doesNotContain(nonce); // code étudiant, AUCUN nonce
    }

    @Test
    void javascript_isolates_student_via_rpc() {
        var a = assembler.assemble("JavaScript", "function doubler(n){ return n*2; }",
                "return doubler(5) === 10;", "MOODIT_OK_js");
        assertThat(a.runtime()).isEqualTo("javascript");
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("grader.js", "student_server.js");
        assertRpcIsolation(a, "return doubler(5) === 10;", "function doubler(n)", "MOODIT_OK_js");
        assertThat(a.files().get(0).content())
                .contains("function doubler(...a)")     // proxy RPC de la fonction
                .contains("unlinkSync('grader.js')");   // auto-suppression du noteur
    }

    /**
     * Le serveur partage le module du code soumis : après lui, il ne doit plus nommer que ses
     * propres identifiants. Un nom nu d'intégrée ou d'objet global y serait celui que l'étudiant
     * a pu redéfinir (fonction d'aide {@code print}, {@code JSON}, variable {@code process}…).
     */
    @Test
    void python_server_takes_its_builtins_before_the_submitted_code() {
        var a = assembler.assemble("Python", "def print(x):\n    return None\ndef f():\n    return 5",
                "return f() == 5", "N");
        String server = a.files().get(1).content();
        assertThat(server).startsWith(
                "import sys as __moodit_sys, json as __moodit_json, builtins as __moodit_b\n");
        String loop = server.substring(server.indexOf("def __moodit_serve():"));
        assertThat(loop)
                .contains("__moodit_b.globals()[m['name']]")
                .contains("__moodit_b.len(objs)")
                .contains("__moodit_b.getattr(objs[m['handle']], m['name'])")
                .contains("__moodit_b.str(e)")
                .contains("except __moodit_b.Exception")
                .contains("__moodit_b.print('\\n' + __moodit_json.dumps(r), flush=True)");
        assertThat(loop).doesNotContainPattern("(?<![.\\w])(print|len|str|getattr|globals)\\(");
        // L'attribut de la poignée ne peut plus porter le nom d'une méthode soumise.
        var withClass = assembler.assemble("Python", "class R:\n    def _h(self):\n        return 1",
                "return R()._h() == 1", "N");
        assertThat(withClass.files().get(0).content())
                .contains("\"__moodit_h\"").doesNotContain("\"_h\"");
    }

    @Test
    void javascript_server_names_only_its_own_identifiers_after_the_submitted_code() {
        for (String language : List.of("JavaScript", "TypeScript")) {
            var a = assembler.assemble(language, "function i(x){ return x; }",
                    "return i(1) === 1;", "N");
            String server = a.files().get(1).content();
            // Objets globaux pris AVANT le code soumis, sans nommer d'identifiant masquable.
            int student = server.indexOf("function i(x)");
            assertThat(server.substring(0, student))
                    .as(language)
                    .contains("const __moodit_G=[].constructor.constructor('return this')();")
                    .contains("__moodit_JSON=__moodit_G.JSON")
                    .contains("__moodit_process=__moodit_G.process")
                    .contains("__moodit_String=__moodit_G.String");
            // Après lui : résolution hors des locales de la boucle, et rien que des noms préfixés.
            String after = server.substring(student + "function i(x){ return x; }".length());
            assertThat(after)
                    // `eval` d'abord ; `exports` n'est qu'un repli (cf. le test d'exécution
                    // typescript_export_forms_are_graded : `export const f = memo(…)`).
                    .startsWith("\nconst __moodit_get=(__moodit_n)=>{ try{ return eval(__moodit_n); }"
                            + "catch(__moodit_e){ let __moodit_x; try{ __moodit_x=exports[__moodit_n]; }"
                            + "catch(__moodit_f){} if(__moodit_x===void 0) throw __moodit_e;"
                            + " return __moodit_x; } };\n")
                    .contains("__moodit_get(__moodit_m.name)(...__moodit_m.args)")
                    .contains("new (__moodit_get(__moodit_m.cls))(...__moodit_m.args)");
            String code = after.replaceAll("'[^']*'", "''");
            assertThat(code).doesNotContainPattern(
                    "(?<![.\\w$])(JSON|process|String|console|objs|hid|buf|line)\\b");
            assertThat(code).doesNotContainPattern("(?<![.\\w$])(d|i|m|r|h|e)(?![\\w$:])");
        }
    }

    @Test
    void typescript_exported_symbols_get_a_proxy() {
        // `export function f` est l'écriture ordinaire d'un module TypeScript : sans mandataire,
        // le harnais ne trouvait pas `f` et une réponse juste était notée fausse.
        var a = assembler.assemble("TypeScript",
                "export function doubler(n: number): number { return n * 2; }\n"
                        + "export const tripler = (n: number): number => n * 3;\n"
                        + "export default class Rect { aire(): number { return 1; } }\n"
                        + "export abstract class Forme { }\n",
                "return doubler(1) === 2 && tripler(1) === 3 && new Rect().aire() === 1;", "N");
        assertThat(a.files().get(0).content())
                .contains("function doubler(...a)")
                .contains("function tripler(...a)")
                .contains("const Rect = new Proxy(")
                .doesNotContain("const Forme");      // le harnais ne la nomme pas
    }

    @Test
    void typescript_named_ts_and_type_checking_disabled() {
        var a = assembler.assemble("TypeScript", "function doubler(n: number): number { return n*2; }",
                "return doubler(5) === 10;", "MOODIT_OK_ts");
        assertThat(a.runtime()).isEqualTo("typescript");
        // Fichiers .ts : transpilés côte à côte par le runner (tsc --noCheck) en .js
        // (student_server.js, résolu par le spawn du grader).
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("grader.ts", "student_server.ts");
        assertThat(a.files().get(0).content()).startsWith("// @ts-nocheck");
        assertRpcIsolation(a, "return doubler(5) === 10;", "function doubler(n: number)", "MOODIT_OK_ts");
    }

    @Test
    void php_isolates_student_via_rpc() {
        var a = assembler.assemble("PHP", "<?php\nfunction doubler($n){ return $n*2; }",
                "return doubler(5) === 10;", "MOODIT_OK_php");
        assertThat(a.runtime()).isEqualTo("php");
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("grader.php", "student_server.php");
        assertRpcIsolation(a, "return doubler(5) === 10;", "function doubler($n)", "MOODIT_OK_php");
        assertThat(a.files().get(0).content())
                .contains("function doubler(...$a)").contains("@unlink('grader.php')");
    }

    @Test
    void bash_isolates_student_via_rpc() {
        var a = assembler.assemble("Bash", "doubler() { echo $(( $1 * 2 )); }",
                "[ \"$(doubler 5)\" = \"10\" ]", "MOODIT_OK_bash");
        assertThat(a.runtime()).isEqualTo("bash");
        // Le code soumis est dans son PROPRE fichier : le répartiteur lit l'identifiant de
        // l'appel avant de le charger, et le charge dans un sous-shell à la sortie capturée. Le
        // répartiteur, lui, n'est pas un fichier — le code soumis pourrait le réécrire.
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("grader.sh", "solution.sh");
        assertThat(a.files().get(0).content()).contains("$(doubler 5)").contains("MOODIT_OK_bash");
        assertThat(a.files().get(1).content()).contains("doubler() {")
                .doesNotContain("MOODIT_OK_bash");
        assertThat(a.files().get(0).content())
                .contains("doubler() { __moodit_rpc doubler").contains("rm -f grader.sh");
        // Le noteur est un seul bloc, analysé en entier par bash avant toute exécution, qui VIDE
        // son fichier en premier : le fd 255 que bash garde ouvert ne rouvre plus ni harnais ni
        // nonce (/proc/<pid>/fd/255, même UID que le code soumis).
        String grader = a.files().get(0).content();
        assertThat(grader).startsWith("{\n: > grader.sh 2>/dev/null; rm -f grader.sh")
                .endsWith("fi\n}\n");
        // La valeur voyage BRUTE après un en-tête « id|statut|longueur » et le noteur en lit
        // exactement la longueur (head -c) ; les arguments partent un par un en hexadécimal
        // (od -v : sans lui, les répétitions se compressent en « * »).
        assertThat(a.files().get(0).content())
                .contains("head -c \"$__z\"").contains("od -An -vtx1").contains("wc -c");
    }

    @Test
    void python_class_proxy_avoids_name_mangling() {
        var a = assembler.assemble("Python", "class Rectangle:\n    def aire(self):\n        return 12",
                "return Rectangle(3, 4).aire() == 12", "MOODIT_OK_r");
        // Dans un corps de classe, `__moodit_rpc` serait manglé (→ _Rectangle__moodit_rpc). On passe
        // donc par globals()[...] (clé string, non manglée).
        assertThat(a.files().get(0).content())
                .contains("class Rectangle:")
                .contains("globals()[\"__moodit_rpc\"]");
    }

    @Test
    void student_name_colliding_with_internals_is_not_proxied() {
        // Un étudiant qui nomme un symbole « __moodit… » n'est PAS proxifié → pas de collision avec
        // l'infrastructure du noteur (fs, _rpc…).
        // Le harnais NOMME __moodit_x : sans le filtre de préfixe, il recevrait un mandataire.
        var a = assembler.assemble("JavaScript", "function __moodit_x(){}\nfunction doubler(n){ return n*2; }",
                "return doubler(5) === 10 && typeof __moodit_x !== 'function';", "MOODIT_OK_x");
        assertThat(a.files().get(0).content())
                .contains("function doubler(...a)")
                .doesNotContain("function __moodit_x(...a)");
    }

    @Test
    void jsx_isolates_render_and_keeps_nonce_out_of_student_reach(@TempDir Path vendorDir) throws Exception {
        Files.writeString(vendorDir.resolve("react-runtime.js"), "module.exports = {};");
        var asm = new CodeAssembler(vendorDir.toString());
        var a = asm.assemble("JSX", "function Composant(){ return React.createElement('h1', null, 'Bonjour'); }",
                "return html.includes('<h1>Bonjour</h1>');", "MOODIT_OK_jsx");
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactly("main.js", "jsx-server.js", "react-runtime.js", "component.tsx")
                .doesNotContain("moodit-nonce.txt", "harness.js");   // plus de fichier nonce ni harnais voisin
        String grader = a.files().get(0).content();
        assertThat(grader)
                .contains("html.includes('<h1>Bonjour</h1>')")       // harnais du prof, inchangé
                .contains("MOODIT_OK_jsx")                           // nonce dans le noteur
                .contains("unlinkSync('main.js')")                  // auto-suppression du noteur
                .contains("op:'mount'").contains("op:'click'");     // proxy DOM (interactif)
        String server = a.files().stream().filter(f -> f.name().equals("jsx-server.js"))
                .findFirst().orElseThrow().content();
        String component = a.files().stream().filter(f -> f.name().equals("component.tsx"))
                .findFirst().orElseThrow().content();
        assertThat(server).doesNotContain("MOODIT_OK_jsx");         // serveur de rendu : aucun nonce
        assertThat(component).contains("Composant").doesNotContain("MOODIT_OK_jsx");
    }

    @Test
    void language_aliases_are_resolved() {
        assertThat(assembler.assemble("js", "function solution(){}", "return true;", "N").runtime())
                .isEqualTo("javascript");
    }

    @Test
    void compiled_languages_are_rejected_here_evaluated_by_docker_runner() {
        // #116 : l'évaluation des compilés passe par sandbox/DockerEvaluator, jamais par
        // l'assembleur du mode exec.
        for (String language : new String[] {"Java", "C#", "Go", "Rust", "C", "C++", "cpp", "cs"}) {
            org.assertj.core.api.Assertions.assertThatThrownBy(
                            () -> assembler.assemble(language, "code", "harnais", "N"))
                    .isInstanceOf(UnsupportedLanguageException.class);
        }
    }

    @Test
    void json_produces_main_and_submission_files() {
        var a = assembler.assemble("JSON", "{\"nom\":\"Alice\"}", "return data.nom === 'Alice';", "N");
        assertThat(a.runtime()).isEqualTo("javascript");
        assertThat(a.files()).extracting(RunnerExec.File::name)
                .containsExactlyInAnyOrder("main.js", "submission.json");
    }

    @Test
    void sql_exposes_student_query_as_solution_view() {
        var a = assembler.assemble("SQL", "SELECT nom FROM t", "SELECT count(*) FROM solution = 1;", "N");
        assertThat(a.runtime()).isEqualTo("sqlite3");
        // Requête unique → solution1, et l'alias « solution » pour la compat mono-requête.
        assertThat(onlyFileContent(a))
                .contains("CREATE VIEW solution1 AS")
                .contains("CREATE VIEW solution AS SELECT * FROM solution1;");
    }

    @Test
    void sql_exposes_each_student_query_as_numbered_view() {
        var a = assembler.assemble("SQL", "SELECT 1;\nSELECT 2", "SELECT 1;", "N");
        String content = onlyFileContent(a);
        assertThat(content)
                .contains("CREATE VIEW solution1 AS")
                .contains("CREATE VIEW solution2 AS");
    }

    @Test
    void sql_wraps_every_statement_so_a_semicolon_cannot_inject() {
        // Tentative d'injection : la 2e instruction ne doit JAMAIS être libre — elle est enfermée
        // dans un CREATE VIEW (où « DROP TABLE » est une erreur de syntaxe, jamais exécutée).
        var a = assembler.assemble("SQL", "SELECT 1;\nDROP TABLE utilisateurs", "SELECT 1;", "N");
        String content = onlyFileContent(a);
        assertThat(content).contains("CREATE VIEW solution2 AS\nDROP TABLE utilisateurs");
        // Aucune instruction DROP au premier niveau (toujours précédée d'un « AS »).
        assertThat(content).doesNotContain(";\nDROP TABLE");
    }

    @Test
    void sql_semicolon_inside_a_string_literal_is_not_a_separator() {
        var a = assembler.assemble("SQL", "SELECT ';' AS x", "SELECT 1;", "N");
        String content = onlyFileContent(a);
        assertThat(content).contains("CREATE VIEW solution1 AS");
        assertThat(content).doesNotContain("CREATE VIEW solution2 AS"); // une seule instruction
    }

    @Test
    void sql_go_or_slash_line_cannot_take_the_answer_out_of_its_view() {
        // Revue #246 : sqlite3 traite une ligne « go » ou « / » seule comme un `;`. Le
        // découpage ne coupait que sur `;` : la suite de la réponse sortait du CREATE VIEW et
        // s'exécutait au premier niveau (commandes point comprises), où elle pouvait imprimer
        // un faux bloc de verdict. Elle est désormais enfermée dans sa propre vue.
        var a = assembler.assemble("SQL", "SELECT 0\ngo\n.print evade\n/\nSELECT 2",
                "SELECT 1;", "N");
        String content = onlyFileContent(a);
        assertThat(content)
                .contains("CREATE VIEW solution1 AS\nSELECT 0\n;")
                .contains("CREATE VIEW solution2 AS\n.print evade\n;")
                .contains("CREATE VIEW solution3 AS\nSELECT 2\n;")
                .doesNotContain("\ngo\n");
    }

    @Test
    void splitSqlStatements_go_and_slash_lines_are_terminators_like_the_sqlite_shell() {
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\n  GO  \nSELECT 2\n/\nSELECT 3"))
                .containsExactly("SELECT 1", "SELECT 2", "SELECT 3");
        // Blancs et commentaires fermés autour : toujours un terminateur (règle du shell).
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\ngo -- fin\nSELECT 2\n\t/ /* x */\r\nSELECT 3"))
                .containsExactly("SELECT 1", "SELECT 2", "SELECT 3");
        // Première ligne du texte, et dernière sans saut de ligne final.
        assertThat(CodeAssembler.splitSqlStatements("go\nSELECT 1\ngo")).containsExactly("SELECT 1");
        // Dans une chaîne, un identifiant ou un commentaire : PAS un terminateur.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 'a\ngo\nb'")).containsExactly("SELECT 'a\ngo\nb'");
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1 /*\ngo\n*/")).containsExactly("SELECT 1 /*\ngo\n*/");
        assertThat(CodeAssembler.splitSqlStatements("SELECT \"a\n/\nb\"")).containsExactly("SELECT \"a\n/\nb\"");
        // Ni « go » collé à autre chose, ni une ligne qui ne fait que commencer par go.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\ngoal\nFROM t\ngo;")).hasSize(1);
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\n/ 2\nFROM t")).hasSize(1);
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\ngo /* ouvert\n*/ FROM t")).hasSize(1);
    }

    @Test
    void filterDumpToData_a_go_line_cannot_smuggle_a_statement_into_phase_2() {
        String dump = "CREATE TABLE t(v);\nINSERT INTO t VALUES(1)\ngo\nSELECT 'forge';\n";
        assertThat(CodeAssembler.filterDumpToData(dump, java.util.Set.of("t")))
                .contains("INSERT INTO t VALUES(1)")
                .doesNotContain("forge");
    }

    @Test
    void python_verdict_uses_the_real_bool_and_refuses_shadowed_builtins() {
        // Revue #246 : un mandataire `bool` masquait la fonction intégrée dans le VERDICT
        // (`bool(__moodit_harness())`), et tout harnais passait.
        var a = assembler.assemble("Python", "def bool(x):\n    return True\ndef f():\n    return 0",
                "return bool(f()) == 1", "N");
        String grader = a.files().get(0).content();
        assertThat(grader)
                .contains("__moodit_bool = __moodit_builtins.bool")
                .contains("__moodit_r = __moodit_bool(__moodit_harness())")
                .doesNotContain("= bool(__moodit_harness())")
                // Refus vérifié AVANT le lancement du processus étudiant.
                .contains("[\"bool\", \"f\"] if hasattr(__moodit_builtins, __n)")
                // Présents tous deux : sinon indexOf vaut -1 et l'ordre ci-dessous passe à vide.
                .contains("if __moodit_shadow:")
                .contains("\"" + CodeAssembler.refusalMark("N") + "Nom r")
                .contains("__moodit_subprocess.Popen");
        assertThat(grader.indexOf("if __moodit_shadow:"))
                .isLessThan(grader.indexOf("__moodit_subprocess.Popen"));
    }

    @Test
    void helper_the_harness_does_not_name_gets_no_proxy_and_no_refusal() {
        // Revue #246 : une fonction d'aide `max`, `sum`, `File` ou `test` que le harnais
        // n'appelle pas était refusée (« Nom réservé ») — 0 sur une réponse juste. Sans
        // mandataire dans le noteur, elle n'y masque plus rien et n'a plus à être refusée.
        String py = assembler.assemble("Python",
                "def max(a, b):\n    return a if a > b else b\ndef plus_grand(a, b, c):\n"
                        + "    return max(a, max(b, c))\nclass sum:\n    pass",
                "return plus_grand(1, 9, 3) == 9", "N").files().get(0).content();
        assertThat(py)
                .contains("[\"plus_grand\"] if hasattr(__moodit_builtins, __n)")
                .contains("def plus_grand(*a):")
                .doesNotContain("def max(*a):")
                .doesNotContain("class sum:");

        String js = assembler.assemble("JavaScript",
                "class File { taille(){ return 1; } }\nfunction parseInt(x){ return 0; }\n"
                        + "const double = (n) => n * 2;",
                "return double(4) === 8;", "N").files().get(0).content();
        assertThat(js)
                .startsWith("const __moodit_shadow=[\"double\"]")
                .contains("function double(...a)")
                .doesNotContain("function parseInt(...a)")
                .doesNotContain("const File = new Proxy");

        String sh = assembler.assemble("Bash", "test() { echo 1; }\ncarre() { echo $(( $1 * $1 )); }",
                "[ \"$(carre 3)\" = 9 ]", "N").files().get(0).content();
        assertThat(sh)
                .contains("for __moodit_n in carre; do")
                .contains("carre() { __moodit_rpc carre \"$@\"; }")
                .doesNotContain("test() { __moodit_rpc");
    }

    @Test
    void name_the_start_code_imposes_is_not_refused_but_an_added_one_still_is() {
        // #22 : une fonction que l'ÉNONCÉ impose sous le nom d'une intégrée (`def sum`) était
        // refusée (« Nom réservé ») et notait 0 une réponse juste. Le code de départ de
        // l'enseignant la déclare : elle garde son mandataire sans être refusée. Un nom que
        // l'étudiant AJOUTE (`abs`) reste refusé.
        String py = assembler.assemble("Python",
                "def abs(x):\n    return 0\ndef sum(l):\n    return 6\nclass len:\n    pass",
                "return abs(sum([1, 2, 3]) - 6) < 1 and len() is not None", "N",
                "def sum(l):\n    pass\nclass len:\n    pass").files().get(0).content();
        assertThat(py)
                .contains("[\"abs\"] if hasattr(__moodit_builtins, __n)")
                .contains("def sum(*a):")
                .contains("class len:");

        String js = assembler.assemble("JavaScript",
                "function parseInt(s){ return 1; }\nconst Number = (x) => 2;\nclass Map {}\n"
                        + "function isNaN(x){ return false; }",
                "return parseInt('1') + Number(1) === 3 && !isNaN(new Map());", "N",
                "export function parseInt(s) {}\nconst Number = (x) => 0;\nclass Map {}")
                .files().get(0).content();
        assertThat(js).startsWith("const __moodit_shadow=[\"isNaN\"]");
        // Le refus porte la MARQUE secrète du cas (nonce « N ») que lit noteShadowRefusal.
        assertThat(js).contains(CodeAssembler.refusalMark("N") + "Nom r");

        String sh = assembler.assemble("Bash", "test() { echo 1; }\nexpr() { echo 2; }",
                "[ \"$(test)\" = 1 ] && [ \"$(expr)\" = 2 ]", "N",
                "function test() {\n  :\n}").files().get(0).content();
        assertThat(sh).contains("for __moodit_n in expr; do")
                .contains("'" + CodeAssembler.refusalMark("N") + "Nom r");

        // Tout imposé : aucune vérification n'est générée en bash.
        String allImposed = assembler.assemble("Bash", "test() { echo 1; }", "[ \"$(test)\" = 1 ]",
                "N", "test() { :; }").files().get(0).content();
        assertThat(allImposed).doesNotContain("for __moodit_n in");

        // Un nom imposé que le NOTEUR emploie lui-même reste vérifié : son mandataire remplacerait
        // l'outil dans la boucle RPC (récursion sans fin, ou erreur), au lieu d'un refus expliqué.
        assertThat(assembler.assemble("Python", "def print(x):\n    return x", "return print(1) == 1",
                "N", "def print(x):\n    pass").files().get(0).content())
                .contains("[\"print\"] if hasattr(__moodit_builtins, __n)");
        // Outils du texte FIXE des mandataires : `list(a)` dans chaque mandataire de fonction,
        // `object` et `globals` dans ceux de classe. Exemptés, le mandataire s'appelait lui-même.
        for (String tool : List.of("list", "object", "globals")) {
            assertThat(assembler.assemble("Python", "def " + tool + "(n):\n    return n * 2",
                    "return " + tool + "(3) == 6", "N", "def " + tool + "(n):\n    pass")
                    .files().get(0).content())
                    .as(tool).contains("[\"" + tool + "\"] if hasattr(__moodit_builtins, __n)");
        }
        // Un nom que le noteur n'écrit que comme CLÉ, PROPRIÉTÉ ou dans un message (`payload['id']`,
        // `.toString('hex')`, `int` dans « intégrée ») n'est pas employé : imposé, il est noté.
        for (String tool : List.of("id", "int", "exit")) {
            assertThat(assembler.assemble("Python", "def " + tool + "(n):\n    return n * 2",
                    "return " + tool + "(3) == 6", "N", "def " + tool + "(n):\n    pass")
                    .files().get(0).content())
                    .as(tool).contains("[] if hasattr(__moodit_builtins, __n)");
        }
        assertThat(assembler.assemble("JavaScript", "function toString(p) { return 'x' + p; }",
                "return toString(1) === 'x1';", "N", "function toString(p) {}")
                .files().get(0).content()).startsWith("const __moodit_shadow=[]");
        assertThat(CodeAssembler.freeIdentifiers("a.b(c, 'd e', \"f\\\"g\") + h['i'] + $j"))
                .containsExactlyInAnyOrder("a", "c", "h", "$j");
        assertThat(assembler.assemble("JavaScript", "class Proxy { v() { return 1; } }",
                "return new Proxy().v() === 1;", "N", "class Proxy {}").files().get(0).content())
                .startsWith("const __moodit_shadow=[\"Proxy\"]");
        assertThat(assembler.assemble("JavaScript", "function JSON() { return 1; }",
                "return JSON() === 1;", "N", "function JSON() {}").files().get(0).content())
                .startsWith("const __moodit_shadow=[\"JSON\"]");
        assertThat(assembler.assemble("Bash", "head() { echo 1; }", "[ \"$(head)\" = 1 ]", "N",
                "head() { :; }").files().get(0).content())
                .contains("for __moodit_n in head; do");
        // L'emplacement des noms refusés ne reste jamais dans le noteur produit.
        for (String language : List.of("Python", "JavaScript", "Bash")) {
            assertThat(assembler.assemble(language, "", "", "N", null).files().get(0).content())
                    .doesNotContain("__moodit_shadow_slot__");
        }

        // Sans code de départ, comportement d'avant : tout nom employé est vérifié.
        assertThat(assembler.assemble("Python", "def sum(l):\n    return 6", "return sum([1]) == 6",
                "N", null).files().get(0).content())
                .contains("[\"sum\"] if hasattr(__moodit_builtins, __n)");
    }

    @Test
    void harnessMentions_matches_whole_identifiers_only() {
        assertThat(CodeAssembler.harnessMentions("return max(1, 2) == 2", "max")).isTrue();
        assertThat(CodeAssembler.harnessMentions("return maximum(1, 2) == 2", "max")).isFalse();
        assertThat(CodeAssembler.harnessMentions("return le_max(1, 2) == 2", "max")).isFalse();
        assertThat(CodeAssembler.harnessMentions("return $f(1) === 2;", "f")).isFalse();
        assertThat(CodeAssembler.harnessMentions("return $f(1) === 2;", "$f")).isTrue();
        assertThat(CodeAssembler.harnessMentions(null, "f")).isFalse();
        // Un appel de MÉTHODE n'emploie pas la fonction homonyme.
        assertThat(CodeAssembler.harnessMentions("return p.max() == 7", "max")).isFalse();
        // Décomposition `...f()` : la FONCTION est employée (revue #246) ; `a?.f()`, `...p.f()`
        // restent des appels de méthode.
        assertThat(CodeAssembler.harnessMentions("return Math.max(...valeurs()) === 3;", "valeurs")).isTrue();
        assertThat(CodeAssembler.harnessMentions("return [...trier([3])].length === 1;", "trier")).isTrue();
        assertThat(CodeAssembler.harnessMentions("return a?.f() === 1;", "f")).isFalse();
        assertThat(CodeAssembler.harnessMentions("return [...p.f()].length;", "f")).isFalse();
        assertThat(CodeAssembler.harnessMentions("return carré(3) == 9", "carré")).isTrue();
        assertThat(CodeAssembler.harnessMentions("return carrée(3) == 9", "carré")).isFalse();
        // Dans le doute (chaîne, commentaire), le nom compte comme employé.
        assertThat(CodeAssembler.harnessMentions("return f() == 'max'", "max")).isTrue();
    }

    @Test
    void javascript_refuses_names_that_shadow_a_global_before_any_use() {
        var a = assembler.assemble("JavaScript", "function Number(x){ return 3; }\nconst f = () => 0;",
                "return Number(f()) === 3;", "N");
        String grader = a.files().get(0).content();
        assertThat(grader)
                .startsWith("const __moodit_shadow=[\"Number\", \"f\"]")
                .contains("(n in [].constructor.constructor('return this')())")
                .contains("\"require\"");
        var ts = assembler.assemble("TypeScript", "function parseInt(x: string): number { return 3; }",
                "return parseInt('1') === 3;", "N");
        assertThat(ts.files().get(0).content())
                .startsWith("// @ts-nocheck\nconst __moodit_shadow=[\"parseInt\"]");
    }

    /** Exécute le noteur Bash assemblé dans un vrai bash (sauté s'il n'y en a pas). → code de sortie. */
    private int runBashGrader(Path dir, String student, String harness) throws Exception {
        org.junit.jupiter.api.Assumptions.assumeTrue(bashAvailable(), "bash absent");
        Path caseDir = Files.createTempDirectory(dir, "cas");
        for (RunnerExec.File f : assembler.assemble("bash", student, harness, "N").files()) {
            Files.writeString(caseDir.resolve(f.name()), f.content());
        }
        Process p = new ProcessBuilder("bash", "grader.sh").directory(caseDir.toFile())
                .redirectErrorStream(true).redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
        assertThat(p.waitFor(60, java.util.concurrent.TimeUnit.SECONDS)).isTrue();
        return p.exitValue();
    }

    private static boolean bashAvailable() {
        try {
            return new ProcessBuilder("bash", "-c", "true").start().waitFor() == 0;
        } catch (Exception e) {
            return false;
        }
    }

    @Test
    void bash_function_output_reaches_the_harness_exactly(@TempDir Path dir) throws Exception {
        // `$(…)` retirait les sauts de ligne finaux et le noteur en rajoutait un : une liste vide
        // comptait 1 ligne — réponse juste notée 0 (revue #246).
        String student = "pairs() { for n in \"$@\"; do [ $((n%2)) -eq 0 ] && echo $n; done; return 0; }\n"
                + "raw() { printf 'a\\n\\n\\n'; }\nnonl() { printf 'x.7'; }\nst() { echo hi; return 3; }\n";
        assertThat(runBashGrader(dir, student, "[ \"$(pairs 1 3 | wc -l)\" -eq 0 ]")).isZero();
        assertThat(runBashGrader(dir, student, "[ \"$(pairs 1 3 | wc -c)\" -eq 0 ]")).isZero();
        assertThat(runBashGrader(dir, student, "[ \"$(pairs 1 3 | wc -l)\" -eq 1 ]")).isEqualTo(1);
        assertThat(runBashGrader(dir, student, "[ \"$(pairs 2 4 | wc -l)\" -eq 2 ]")).isZero();
        assertThat(runBashGrader(dir, student, "[ \"$(raw | wc -l)\" -eq 3 ]")).isZero();
        assertThat(runBashGrader(dir, student, "[ \"$(nonl | wc -c)\" -eq 3 ] && [ \"$(nonl)\" = x.7 ]")).isZero();
        // Le statut voyage toujours avec la valeur.
        assertThat(runBashGrader(dir, student, "st >/dev/null; [ $? -eq 3 ]")).isZero();
        assertThat(runBashGrader(dir, student, "[ \"$(st)\" = hi ]")).isZero();
    }

    @Test
    void bash_refuses_names_that_shadow_a_command_and_propagates_the_status() {
        var a = assembler.assemble("Bash", "test() { :; }\nest_pair() { return 1; }",
                "test \"$(est_pair 4)\" = 9", "N");
        String grader = a.files().get(0).content();
        // Refus par `type -t` dans l'image, AVANT de définir les mandataires.
        assertThat(grader).contains("for __moodit_n in test est_pair; do if [ -n \"$(type -t");
        assertThat(grader.indexOf("type -t")).isLessThan(grader.indexOf("test() { __moodit_rpc"));
        // Le statut de l'appel réel voyage avec la valeur et devient celui du mandataire.
        assertThat(grader).contains("__moodit_st=$?").contains("exit \"$__s\"");
        // Sans fonction soumise : pas de boucle de refus (une liste vide serait inutile).
        assertThat(assembler.assemble("Bash", "x=1", "true", "N").files().get(0).content())
                .doesNotContain("for __moodit_n in");
    }

    @Test
    void splitSqlStatements_ignores_comments_and_blank_segments() {
        // Un commentaire de fin seul après le ; ne compte pas comme une instruction.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1; -- fini\n")).containsExactly("SELECT 1");
        assertThat(CodeAssembler.splitSqlStatements("  ;;  ")).isEmpty();
    }

    @Test
    void splitSqlStatements_un_tiret_isole_n_ouvre_pas_de_commentaire() {
        // « 5-3 » est une soustraction : seul « -- » ouvre un commentaire de ligne.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 5-3; SELECT 2"))
                .containsExactly("SELECT 5-3", "SELECT 2");
    }

    @Test
    void splitSqlStatements_un_point_virgule_dans_un_commentaire_de_ligne_ne_separe_pas() {
        // Commentaire en début de ligne (après un saut de ligne) et « ; » juste avant le saut de ligne.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1\n-- a;b\nFROM t"))
                .containsExactly("SELECT 1\n-- a;b\nFROM t");
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1 -- x;\nFROM t"))
                .containsExactly("SELECT 1 -- x;\nFROM t");
    }

    @Test
    void splitSqlStatements_un_point_virgule_dans_un_commentaire_de_bloc_ne_separe_pas() {
        // « */ » qui précède l'ouverture « /* » n'est pas la fermeture du commentaire.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 2*/*c;*/3"))
                .containsExactly("SELECT 2*/*c;*/3");
        assertThat(CodeAssembler.splitSqlStatements("SELECT 1 /* a; b */ FROM t; SELECT 2"))
                .containsExactly("SELECT 1 /* a; b */ FROM t", "SELECT 2");
    }

    @Test
    void splitSqlStatements_un_point_virgule_dans_un_identifiant_crochete_ne_separe_pas() {
        assertThat(CodeAssembler.splitSqlStatements("SELECT [a][x;y] FROM t"))
                .containsExactly("SELECT [a][x;y] FROM t");
        assertThat(CodeAssembler.splitSqlStatements("SELECT [x;] FROM t; SELECT 2"))
                .containsExactly("SELECT [x;] FROM t", "SELECT 2");
    }

    @Test
    void splitSqlStatements_litteral_final_et_delimiteurs_doubles() {
        // Littéral fermé sur le DERNIER caractère, et délimiteur doublé (échappé) contenant un « ; ».
        assertThat(CodeAssembler.splitSqlStatements("SELECT 'x'")).containsExactly("SELECT 'x'");
        assertThat(CodeAssembler.splitSqlStatements("SELECT 'a'';b'; SELECT \"c;d\"; SELECT `e;f`"))
                .containsExactly("SELECT 'a'';b'", "SELECT \"c;d\"", "SELECT `e;f`");
        // Littéral ne contenant qu'un guillemet échappé (« '''' ») : bien refermé avant le « ; ».
        assertThat(CodeAssembler.splitSqlStatements("SELECT ''''; SELECT 2"))
                .containsExactly("SELECT ''''", "SELECT 2");
        // Littéral jamais fermé : on garde tout jusqu'au bout.
        assertThat(CodeAssembler.splitSqlStatements("SELECT 'a;b")).containsExactly("SELECT 'a;b");
    }

    @Test
    void sql_readonly_fences_the_verdict_with_nonce_sentinels() {
        // Lecture seule : la sortie du verdict est encadrée par les sentinelles au nonce.
        String ro = onlyFileContent(assembler.assemble("SQL", "SELECT 1", "SELECT 1;", "N"));
        assertThat(ro).contains("SELECT 'N_VERDICT_START'").contains("SELECT 'N_VERDICT_END'");
    }

    @Test
    void sql_marker_is_detected() {
        assertThat(CodeAssembler.sqlHasStudentMarker("CREATE TABLE t(n);\n-- @student\nSELECT 1;")).isTrue();
        assertThat(CodeAssembler.sqlHasStudentMarker("SELECT count(*) FROM solution1;")).isFalse();
    }

    @Test
    void sql_marker_in_student_code_is_ignored_in_readonly() {
        // SÉCURITÉ : « -- @student » dans le CODE de l'étudiant reste un simple commentaire — le mode
        // (et le découpage) ne dépend QUE du harnais. Ici pas de marqueur au harnais → lecture seule.
        var a = assembler.assemble("SQL", "SELECT nom FROM t -- @student", "SELECT 1;", "N");
        assertThat(onlyFileContent(a)).contains("CREATE VIEW solution1 AS");
    }

    @Test
    void sql_phase1_sandboxes_student_between_setup_and_fenced_dump() {
        String harness = "CREATE TABLE t (n INT);\nINSERT INTO t VALUES (1);\n"
                + "-- @student\n"
                + "SELECT (SELECT count(*) FROM t) = 0;";
        String content = onlyFileContent(assembler.assembleSqlPhase1("DELETE FROM t", harness, "N"));
        // Setup AVANT le code étudiant ; le verdict du prof (après marqueur) n'apparaît PAS en phase 1.
        assertThat(content.indexOf("INSERT INTO t")).isLessThan(content.indexOf("DELETE FROM t"));
        assertThat(content).doesNotContain("SELECT (SELECT count(*)");
        // Le dump est encadré et vient APRÈS le code étudiant.
        assertThat(content).contains(".dump");
        assertThat(content.indexOf("DELETE FROM t")).isLessThan(content.indexOf(".print N_DUMP_START"));
    }

    @Test
    void sql_phase1_does_not_restrict_student_code() {
        // Isolation : en phase 1 (bac à sable jetable) le DDL de l'étudiant est autorisé, pas filtré.
        String harness = "CREATE TABLE t (n INT);\n-- @student\nSELECT 1;";
        String content = onlyFileContent(assembler.assembleSqlPhase1("DROP TABLE t;\nCREATE TABLE t(n)", harness, "N"));
        assertThat(content).contains("DROP TABLE t");
    }

    @Test
    void sql_phase2_loads_data_then_fences_the_verdict() {
        String harness = "CREATE TABLE t (n INT);\n-- @student\nSELECT (SELECT count(*) FROM t) = 0;";
        String data = "CREATE TABLE t(n INT);\n;\nINSERT INTO t VALUES(1);\n;\n";
        String content = onlyFileContent(assembler.assembleSqlPhase2(data, harness, "N"));
        // Données d'abord, puis verdict encadré ; le code étudiant n'apparaît nulle part.
        assertThat(content.indexOf("INSERT INTO t VALUES(1)"))
                .isLessThan(content.indexOf("SELECT 'N_VERDICT_START'"));
        assertThat(content).contains("SELECT (SELECT count(*) FROM t) = 0");
    }

    @Test
    void sqlWorkingTables_lists_setup_tables_only() {
        String harness = "CREATE TABLE utilisateurs (nom TEXT, actif INTEGER);\n"
                + "CREATE TABLE roles (id INT);\n-- @student\n"
                + "CREATE TEMP TABLE attendu (n INT);\nSELECT 1;"; // après le marqueur → PAS listée
        assertThat(CodeAssembler.sqlWorkingTables(harness)).containsExactlyInAnyOrder("utilisateurs", "roles");
    }

    @Test
    void filterDumpToData_keeps_only_whitelisted_tables_and_inserts() {
        // Dump réaliste, avec une table de plomberie de l'environnement (« argv », que posait
        // l'ancien paquet sqlite3 de Piston) : seule la liste blanche des tables du harnais passe.
        String dump = "PRAGMA foreign_keys=OFF;\n"
                + "BEGIN TRANSACTION;\n"
                + "CREATE TABLE argv (arg text);\n"
                + "CREATE TABLE t(n INT);\n"
                + "INSERT INTO t VALUES(1);\n"
                + "CREATE TABLE triche(x INT);\n"       // table fabriquée par l'étudiant, hors liste
                + "INSERT INTO triche VALUES(9);\n"
                + "CREATE VIEW v AS SELECT * FROM t;\n"
                + "CREATE TRIGGER trg AFTER INSERT ON t BEGIN SELECT 1; END;\n"
                + "COMMIT;\n";
        String data = CodeAssembler.filterDumpToData(dump, java.util.Set.of("t"));
        assertThat(data).contains("CREATE TABLE t(n INT)").contains("INSERT INTO t VALUES(1)");
        // Objets exécutables + transaction/PRAGMA : jetés.
        assertThat(data).doesNotContain("CREATE VIEW").doesNotContain("CREATE TRIGGER")
                .doesNotContain("PRAGMA").doesNotContain("BEGIN TRANSACTION").doesNotContain("COMMIT");
        // Hors liste blanche : plomberie « argv » ET table fabriquée par l'étudiant « triche ».
        assertThat(data).doesNotContain("argv").doesNotContain("triche");
    }

    @Test
    void run_returns_student_code_verbatim() {
        var a = assembler.assembleRun("Python", "print('hi')");
        assertThat(a.runtime()).isEqualTo("python");
        assertThat(onlyFileContent(a)).isEqualTo("print('hi')");
    }

    @Test
    void unsupported_language_throws() {
        assertThatThrownBy(() -> assembler.assemble("COBOL", "x", "y", "N"))
                .isInstanceOf(UnsupportedLanguageException.class);
    }

    @Test
    void null_code_and_harness_are_tolerated() {
        var a = assembler.assemble("Python", null, null, "N");
        assertThat(a.files()).isNotEmpty();
    }
}
