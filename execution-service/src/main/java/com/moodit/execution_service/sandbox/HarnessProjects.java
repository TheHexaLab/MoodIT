package com.moodit.execution_service.sandbox;

import com.moodit.execution_service.assembly.UnsupportedLanguageException;
import com.moodit.execution_service.dto.TestCaseInput;

import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Construit l'ARBORESCENCE DE PROJET envoyée au conteneur runner d'un langage compilé (#116) :
 * un dossier {@code cases/<i>/src/} par harnais, contenant le code soumis dans son fichier et le
 * harnais du prof dans un autre, précédé du marqueur {@code __MOODIT_HARNAIS__}.
 *
 * <p>Le harnais est un CORPS qui renvoie un booléen, et c'est la seule forme notée. Le
 * superviseur le compile dans un programme séparé — le NOTEUR, sous un UID séparé — et le code
 * soumis seul dans un autre, le SERVEUR. Le noteur appelle des bouchons typés générés d'après
 * les signatures réellement présentes dans le code soumis, et il est le seul à détenir le nonce
 * du verdict. Un harnais au format framework (JUnit, NUnit, {@code go test}, {@code cargo
 * test}) est refusé en amont par {@code ExecutionService} : il était compilé AVEC le code de
 * l'étudiant, donc forgeable, et il n'arrive jamais jusqu'ici.
 *
 * <p>Deux CANARIS sont ajoutés en fin de liste (indices N et N+1) : des cas dont le harnais est
 * un gabarit {@code __MOODIT_A__ == __MOODIT_B__} que le superviseur instancie à l'exécution
 * avec des valeurs tirées au sort — l'un doit réussir, l'autre échouer —, à une position
 * mélangée parmi les cas réels. Ils vérifient que la chaîne de notation tranche encore dans les
 * DEUX sens, et ils attrapent un forgeage AVEUGLE (un code soumis qui ne distingue pas un canari
 * d'un cas réel finit par rendre vert celui qui doit échouer) ou un GEL sélectif (les deux
 * canaris gelés pendant qu'un cas réel passe) : un canari contredit, ou les deux gelés, avec un
 * cas réel vert donnent le verdict {@code incoherents} (falsification probable, cas verts mis à
 * zéro par {@code DockerEvaluator}) ; un canari seul expiré ou tué par signal, l'autre confirmé,
 * n'accuse pas. Un canari non jugé (sauté, avant ou après avoir tourné, compilation non
 * concluante, cas interrompu) n'accuse jamais lui-même : un canari expiré ou tué dont l'autre n'a
 * pas été jugé donne {@code indetermines} ; un canari CONTREDIT de façon concluante accuse quel
 * que soit l'état de l'autre. Règles exactes :
 * {@code canary_verdict}, supervisor.py.
 *
 * <p>Le protocole miroir vit dans {@code docker/runners/common/supervisor.py} ; garder en phase.
 */
public final class HarnessProjects {

    private HarnessProjects() {
    }

    /** Projet prêt à copier dans /box : chemins relatifs → contenu, plus la liste des cas. */
    public record Project(String runnerLanguage, Map<String, String> files, int caseCount) {}

    /** Langage canonique du runner, ou exception si le langage n'est pas un compilé pris en charge. */
    public static String runnerLanguage(String language) {
        String lang = language == null ? "" : language.trim().toLowerCase(Locale.ROOT);
        return switch (lang) {
            case "java" -> "java";
            case "cs", "c-sharp", "csharp", "c#" -> "csharp";
            case "go", "golang" -> "go";
            case "rust" -> "rust";
            case "c" -> "c";
            case "cpp", "cplusplus", "c++" -> "cpp";
            default -> throw new UnsupportedLanguageException(
                    "Langage compilé non pris en charge par le runner : " + language);
        };
    }

    public static Project build(String language, String studentCode, List<TestCaseInput> cases,
            Integer timeoutMs) {
        return build(language, studentCode, cases, timeoutMs, null);
    }

    /**
     * {@code budgetMs} : budget GLOBAL du job (le mur du conteneur moins une marge). Le
     * superviseur s'y arrête et renvoie les verdicts obtenus plutôt que de se faire tuer au
     * mur — un conteneur tué perd TOUT le travail (502, tentative supprimée côté core).
     */
    public static Project build(String language, String studentCode, List<TestCaseInput> cases,
            Integer timeoutMs, Long budgetMs) {
        return build(language, studentCode, cases, timeoutMs, budgetMs, null);
    }

    /**
     * {@code startCode} : code de départ de la question, transmis au superviseur ({@code
     * start_code}), qui y lit l'API que le harnais appelle en Rust (#116). Absent : chaîne vide,
     * l'API est alors lue dans le code soumis (toujours le cas des autres compilés).
     */
    public static Project build(String language, String studentCode, List<TestCaseInput> cases,
            Integer timeoutMs, Long budgetMs, String startCode) {
        String lang = runnerLanguage(language);
        String code = studentCode == null ? "" : studentCode;
        Map<String, String> files = new LinkedHashMap<>();

        StringBuilder caseList = new StringBuilder();
        int index = 0;
        // UNE fois par job (revue #246) : il ne dépend que du code soumis, et le recalculer à
        // chaque cas et canari relisait tout le code, place du sandbox tenue.
        String studentFile = rpcStudentFile(lang, code);
        for (TestCaseInput testCase : cases) {
            addCase(files, lang, studentFile, index, code,
                    testCase.harnessCode() == null ? "" : testCase.harnessCode());
            caseList.append(index > 0 ? "," : "")
                    .append("{\"index\":").append(index)
                    .append(",\"name\":").append(jsonString(testCase.name()))
                    .append("}");
            index++;
        }
        // Canaris (voir javadoc) : harnais gabarit instancié par le superviseur.
        for (String kind : new String[] {"pass", "fail"}) {
            addCase(files, lang, studentFile, index, code, canaryHarness(lang));
            caseList.append(",{\"index\":").append(index)
                    .append(",\"canary\":\"").append(kind).append("\"}");
            index++;
        }

        files.put("job.json", "{\"language\":\"" + lang + "\","
                + "\"timeout_ms\":" + (timeoutMs == null ? "null" : timeoutMs.toString()) + ","
                + "\"budget_ms\":" + (budgetMs == null ? "null" : budgetMs.toString()) + ","
                + "\"start_code\":" + jsonString(startCode == null ? "" : startCode) + ","
                + "\"cases\":[" + caseList + "]}");
        return new Project(lang, files, cases.size());
    }

    // ── disposition par langage ───────────────────────────────────────────────

    /** Extension du fichier portant le harnais booléen marqué, par langage runner. */
    private static String rpcExtension(String lang) {
        return switch (lang) {
            case "java" -> "java";
            case "csharp" -> "cs";
            case "go" -> "go";
            case "rust" -> "rs";
            case "cpp" -> "cpp";
            default -> "c";
        };
    }

    /**
     * Nom du fichier du code étudiant sur le chemin RPC. Le superviseur le reconnaît par son
     * nom : il le compile SEUL, sans jamais lui adjoindre le harnais.
     */
    private static String rpcStudentFile(String lang, String studentCode) {
        return switch (lang) {
            case "java" -> javaFileName(studentCode, "Solution");
            case "csharp" -> "solution.cs";
            case "go" -> "main.go";
            case "rust" -> "solution.rs";
            case "cpp" -> "solution.cpp";
            default -> "solution.c";
        };
    }

    /**
     * Dépose les fichiers d'un cas : le code soumis, et le harnais du prof MARQUÉ.
     *
     * <p>Le harnais est un corps qui renvoie un booléen, et le superviseur le compile dans un
     * PROCESSUS SÉPARÉ, sous un UID SÉPARÉ, avec le nonce. Il n'entre jamais dans le processus de
     * l'étudiant, qui ne peut donc ni le lire, ni le modifier, ni forger son résultat : les
     * attaques in-process (artefact compilé, flux de sortie, interposition de printf, dup2,
     * lecture de sa propre mémoire) n'ont plus de cible.
     *
     * <p>C'est le SEUL chemin. Le format « vraie classe de test du framework » (JUnit, NUnit,
     * go test, cargo test, moodit_check.h), introduit puis retiré dans #116, compilait le harnais
     * AVEC le code de l'étudiant : le processus qui détenait le secret était celui que l'étudiant
     * contrôle, et cinq canaux de forge y ont été démontrés. Il n'a jamais été déployé, donc
     * aucune question existante n'en dépend ; un harnais qui en porte le marqueur est refusé par
     * {@link DockerEvaluator#frameworkHarnessRejection} avec un diagnostic, plutôt que noté par
     * un chemin dont on sait qu'il est contournable.
     */
    private static void addCase(Map<String, String> files, String lang, String studentFile,
            int index, String studentCode, String harnessCode) {
        String base = "cases/" + index + "/src/";
        files.put(base + studentFile, studentCode);
        files.put(base + "harnais_rpc." + rpcExtension(lang),
                "// Harnais booléen du prof — compilé DANS LE NOTEUR, jamais avec le code de\n"
                + "// l'étudiant. Tout ce qui suit le marqueur est son corps.\n"
                + "__MOODIT_HARNAIS__\n" + harnessCode);
    }

    // ── canaris par langage — un corps booléen dont les deux valeurs (__MOODIT_A__ et
    //    __MOODIT_B__) sont tirées au sort par le superviseur à l'exécution : l'un doit réussir,
    //    l'autre échouer. Ils vérifient que la chaîne tranche encore dans les DEUX sens et
    //    attrapent un forgeage aveugle ou un gel sélectif (cf. javadoc de la classe) ──

    private static String canaryHarness(String lang) {
        // Forme BOOLÉENNE, comme tous les harnais : une comparaison de deux valeurs tirées au
        // sort. L'un des deux canaris les reçoit égales (il doit réussir), l'autre différentes
        // (il doit échouer). Si la chaîne de notation rendait tout vert — par défaut, ou parce
        // qu'un code soumis forge à l'aveugle, sans pouvoir distinguer un canari d'un cas
        // réel —, le canari qui doit échouer le dirait (cf. javadoc de la classe).
        return switch (lang) {
            case "go" -> "return __MOODIT_A__ == __MOODIT_B__\n";
            case "rust" -> "__MOODIT_A__ == __MOODIT_B__\n";
            // Java, C#, C et C++ : même syntaxe.
            default -> "return __MOODIT_A__ == __MOODIT_B__;\n";
        };
    }


    // ── utilitaires ───────────────────────────────────────────────────────────

    /**
     * Déclaration de TYPE : modificateurs (groupe 1) et nom (groupe 2). Identifiant Java complet,
     * Unicode compris — {@code \w} ne reconnaît que l'ASCII, et {@code public class Réponse}
     * devenait {@code R.java}. Toute suite de modificateurs et d'annotations, {@code sealed},
     * {@code non-sealed} et {@code strictfp} compris ; une annotation peut porter des arguments
     * ({@code @SuppressWarnings("unchecked") public class Solution}, littéral déjà blanchi). Tête en {@code [ \t]*} et non
     * {@code \s*} : un {@code \s*} en début de motif multiligne avale les sauts de ligne, et
     * le moteur repartait de chaque ligne jusqu'au bout de la source (temps quadratique).
     * Modificateurs bornes a dix : le moteur Java repete un groupe par RECURSION, et une
     * ligne de milliers de {@code static} faisait deborder la pile (StackOverflowError).
     * Une déclaration compte aussi APRÈS un {@code ;} ou une {@code }} sur la même ligne
     * ({@code import java.util.*; public class Rectangle}, {@code class Aide { } public class
     * Solution}) : ancrée au seul début de ligne, elle n'était pas vue, le fichier prenait le nom
     * d'un autre type, et javac refusait la classe publique — 0 sur une réponse juste. Une
     * annotation peut avoir une espace avant sa parenthèse ({@code @SuppressWarnings ("x")}) et
     * une annotation imbriquée en argument ({@code @A(b = @B(1))}), sur un niveau, et être collée
     * au mot suivant ({@code @A(1)public class B}). Ses arguments sont lus paire de parenthèses
     * par paire (au plus huit), jamais caractère par caractère : un groupe répété à chaque
     * caractère est récursif dans le moteur Java, et une annotation de quelques milliers de
     * caractères faisait déborder la pile (StackOverflowError, 500, tentative supprimée).
     * Une déclaration compte encore après une {@code )} : celle d'une annotation écrite sur
     * plusieurs lignes ({@code @SuppressWarnings({…\n}) public class R}) ou imbriquée sur plus
     * d'un niveau ; et un saut de page peut la précéder.
     */
    private static final Pattern JAVA_TYPE_DECL = Pattern.compile(
            "(?m)(?:^|(?<=[;})]))[ \\t\\f]*((?:@[\\p{javaJavaIdentifierPart}.]+(?:\\s*\\([^()\\n]*(?:\\([^()\\n]*\\)[^()\\n]*){0,8}\\)\\s*|\\s+)"
            + "|(?:public|protected|private|static|final|abstract|sealed|non-sealed|strictfp)\\s+){0,10})"
            + "(?:class|interface|record|enum|@interface)\\s+"
            + "(\\p{javaJavaIdentifierStart}\\p{javaJavaIdentifierPart}*)");
    private static final Pattern PUBLIC_MOD = Pattern.compile("(?<![\\w-])public\\s");

    /**
     * Fin du littéral caractère ouvert par l'apostrophe en {@code open}, ou -1 si ce n'en est
     * pas un. Reconnu par son CONTENU : un seul caractère (point de code) puis l'apostrophe
     * ({@code 'x'}), ou un échappement (barre oblique inverse, échappement Unicode, accolades
     * Rust comprises) refermé sur la même ligne dans les 12 caractères. Toute autre apostrophe
     * est une durée de vie Rust ({@code 'a}, {@code 'static}) : la prendre pour un littéral
     * blanchissait jusqu'à l'apostrophe suivante, même proche.
     */
    private static int charLiteralEnd(String source, int open) {
        int n = source.length();
        int k = open + 1;
        if (k >= n || source.charAt(k) == '\n') {
            return -1;
        }
        if (source.charAt(k) != '\\') {
            int end = k + Character.charCount(source.codePointAt(k));
            return end < n && source.charAt(end) == '\'' ? end : -1;
        }
        int limit = Math.min(n, open + 13);
        for (int j = k; j < limit; j++) {
            char ch = source.charAt(j);
            if (ch == '\n') {
                return -1;
            }
            if (ch == '\\') {
                if (j + 1 < limit && source.charAt(j + 1) == '\n') {
                    return -1;
                }
                j++;
            } else if (ch == '\'') {
                return j;
            }
        }
        return -1;
    }

    /**
     * Fin (exclusive) de la chaîne brute qui commence en {@code start}, ou -1 si aucune n'y
     * commence : Rust {@code r"…"}, {@code r#"…"#} (autant de {@code #} à la fermeture),
     * {@code br"…"}, {@code cr"…"} ; C++ {@code R"délim(…)délim"}, préfixes {@code u8}, {@code u}, {@code U},
     * {@code L} compris. Jamais au milieu d'un identifiant ({@code bar"x"} n'en est pas une).
     * Non fermée : jusqu'à la fin de la source, comme les autres littéraux.
     */
    private static int rawStringEnd(String source, int start) {
        int n = source.length();
        if (start > 0 && Character.isJavaIdentifierPart(source.charAt(start - 1))) {
            return -1;
        }
        int i = start;
        if (source.startsWith("br", i) || source.startsWith("cr", i)) {
            i += 2;
        } else if (source.charAt(i) == 'r') {
            i += 1;
        } else {
            for (String prefix : new String[] {"u8R", "uR", "UR", "LR", "R"}) {
                if (source.startsWith(prefix + "\"", i)) {
                    int open = i + prefix.length() + 1;
                    // Délimiteur de 16 caractères au plus : recherche bornée, pour qu'une suite
                    // de `R"` sans parenthèse ne coûte pas un parcours entier chacun.
                    int paren = source.substring(open, Math.min(n, open + 17)).indexOf('(');
                    paren = paren < 0 ? -1 : open + paren;
                    if (paren < 0
                            || source.substring(open, paren).matches(".*[\\s\\\\)].*")) {
                        return -1;
                    }
                    String close = ")" + source.substring(open, paren) + "\"";
                    int end = source.indexOf(close, paren + 1);
                    return end < 0 ? n : end + close.length();
                }
            }
            return -1;
        }
        int hashes = 0;
        while (i < n && source.charAt(i) == '#') {
            hashes++;
            i++;
        }
        if (i >= n || source.charAt(i) != '"') {
            return -1;
        }
        String close = "\"" + "#".repeat(hashes);
        int end = source.indexOf(close, i + 1);
        return end < 0 ? n : end + close.length();
    }

    /**
     * Source SANS commentaires ni littéraux (remplacés par des espaces, lignes préservées) :
     * un {@code class X} dans un commentaire ou une chaîne leurrait le choix de la classe
     * principale — un étudiant qui garde une ancienne version en commentaire voyait le fichier
     * déposé nommé d'après la classe COMMENTÉE, et sa soumission correcte échouait à la
     * compilation avec un diagnostic qui ne désigne pas la cause. Blocs de texte Java
     * ({@code \"\"\"}) compris, ainsi que les chaînes brutes Go ({@code `…`}) et verbatim C#
     * ({@code @"…"}, guillemet doublé, sans échappement par barre), les chaînes brutes Rust
     * ({@code r"…"}, {@code r#"…"#}, {@code br"…"}, {@code cr"…"}) et C++
     * ({@code R"délim(…)délim"}), voir {@link #rawStringEnd}, et les littéraux caractère
     * reconnus par leur contenu, une durée de vie Rust ({@code 'a}) restant du code, voir
     * {@link #charLiteralEnd} : sans elles, un
     * {@code func TestX(} ou un {@code [Test]} cité dans une telle chaîne d'un harnais booléen
     * passait pour du code, et la question entière était refusée comme « classe de test du
     * framework » (revue #246).
     */
    static String withoutCommentsOrLiterals(String source) {
        return withoutCommentsOrLiterals(source, false);
    }

    /**
     * Idem ; {@code nestedComments} : les commentaires de bloc S'IMBRIQUENT (Rust). Un ancien
     * test mis en commentaire qui en contient un autre se refermait au premier {@code *}{@code /}
     * intérieur, et son {@code #[test]} passait pour du code : question valide refusée comme
     * « framework » (revue #246). Faux pour les autres langages, où le premier ferme.
     */
    static String withoutCommentsOrLiterals(String source, boolean nestedComments) {
        StringBuilder res = new StringBuilder(source.length());
        int i = 0;
        int n = source.length();
        while (i < n) {
            char c = source.charAt(i);
            int rawEnd = rawStringEnd(source, i);
            if (rawEnd > 0) {
                // Chaîne brute Rust (`r"…"`, `r#"…"#`, `br"…"`, `cr"…"`) ou C++ (`R"délim(…)délim"`) :
                // ni guillemet ni barre n'y ferment quoi que ce soit (revue #246).
                for (; i < rawEnd; i++) {
                    res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                }
                continue;
            }
            if (c == '/' && i + 1 < n && source.charAt(i + 1) == '/') {
                while (i < n && source.charAt(i) != '\n') {
                    res.append(' ');
                    i++;
                }
            } else if (c == '/' && i + 1 < n && source.charAt(i + 1) == '*') {
                res.append("  ");
                i += 2;
                int depth = 1;
                while (i < n) {
                    if (source.charAt(i) == '*' && i + 1 < n && source.charAt(i + 1) == '/') {
                        res.append("  ");
                        i += 2;
                        if (--depth == 0) {
                            break;
                        }
                    } else if (nestedComments && source.charAt(i) == '/' && i + 1 < n
                            && source.charAt(i + 1) == '*') {
                        res.append("  ");
                        i += 2;
                        depth++;
                    } else {
                        res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                        i++;
                    }
                }
            } else if (c == '`') {   // chaîne brute Go : jusqu'au prochain accent grave
                res.append(' ');
                i++;
                while (i < n && source.charAt(i) != '`') {
                    res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                    i++;
                }
                if (i < n) {
                    res.append(' ');
                    i++;
                }
            } else if (c == '@' && i + 1 < n && (source.charAt(i + 1) == '"'
                    || (source.charAt(i + 1) == '$' && i + 2 < n && source.charAt(i + 2) == '"'))) {
                // Chaîne verbatim C# (`@"…"`, `@$"…"`) : `""` y est un guillemet, `\` un caractère.
                int open = source.indexOf('"', i);
                for (int k = i; k <= open; k++) {
                    res.append(' ');
                }
                i = open + 1;
                while (i < n) {
                    if (source.charAt(i) == '"' && i + 1 < n && source.charAt(i + 1) == '"') {
                        res.append("  ");
                        i += 2;
                    } else if (source.charAt(i) == '"') {
                        res.append(' ');
                        i++;
                        break;
                    } else {
                        res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                        i++;
                    }
                }
            } else if (c == '"' && i + 2 < n
                    && source.charAt(i + 1) == '"' && source.charAt(i + 2) == '"') {
                res.append("   ");
                i += 3;
                while (i + 2 < n && !(source.charAt(i) == '"'
                        && source.charAt(i + 1) == '"' && source.charAt(i + 2) == '"')) {
                    // Échappement (`\"""`, `\<fin de ligne>`) : le caractère suivant appartient
                    // au bloc — un `\"""` le refermait trop tôt, et le reste du fichier était
                    // blanchi (mauvais nom de fichier, 0 sur une réponse juste).
                    if (source.charAt(i) == '\\' && i + 1 < n) {
                        res.append(' ').append(source.charAt(i + 1) == '\n' ? '\n' : ' ');
                        i += 2;
                        continue;
                    }
                    res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                    i++;
                }
                i = i + 2 < n ? i + 3 : n;
                res.append("   ");
            } else if (c == '\'' && charLiteralEnd(source, i) < 0) {
                // Apostrophe qui ne ferme pas un littéral caractère proche : une durée de vie
                // Rust (`&'static str`, `'a`). La prendre pour un littéral blanchissait jusqu'à
                // la prochaine apostrophe, et la fin d'une chaîne passait pour du code (un
                // `#[test]` cité y faisait refuser la question entière, revue #246).
                res.append(c);
                i++;
            } else if (c == '"' || c == '\'') {
                char quote = c;
                res.append(' ');
                i++;
                while (i < n && source.charAt(i) != quote) {
                    if (source.charAt(i) == '\\' && i + 1 < n) {
                        res.append("  ");
                        i += 2;
                    } else {
                        res.append(source.charAt(i) == '\n' ? '\n' : ' ');
                        i++;
                    }
                }
                if (i < n) {
                    res.append(' ');
                    i++;
                }
            } else {
                res.append(c);
                i++;
            }
        }
        return res.toString();
    }

    /**
     * Nom de fichier imposé par javac : celui du type PUBLIC DE PREMIER NIVEAU, sinon le premier
     * type de premier niveau, sinon {@code fallback}. Seul un type de premier niveau impose son
     * nom : une classe imbriquée publique, rencontrée avant, ne compte pas (profondeur
     * d'accolades lue sur la source sans commentaires ni littéraux). SEUL lecteur du nom de
     * fichier Java : la notation et le bouton « Exécuter » ({@code CodeAssembler}) l'appellent.
     */
    public static String javaFileName(String source, String fallback) {
        String name = javaTypeName(source);
        // Nom trop long pour un nom de fichier : le dépôt dans le conteneur échouait (502, tentative
        // supprimée). Fichier de repli : javac rend une erreur de compilation lisible, la
        // notation la refuse en amont avec un message clair (DockerEvaluator.reservedNameRejection).
        return (name != null && !javaTypeNameTooLong(name) && !javaTypeNameUnsafe(name)
                ? name : fallback) + ".java";
    }

    /**
     * Plafond, en octets UTF-8, d'un nom de type Java qui devient un nom de fichier. Linux borne un
     * nom de fichier à 255 octets ; javac y ajoute {@code .class} et, pour une classe imbriquée,
     * {@code $Interne} : 200 laisse cette marge.
     */
    public static final int MAX_JAVA_TYPE_NAME_BYTES = 200;

    /** Le nom de type dépasse-t-il {@link #MAX_JAVA_TYPE_NAME_BYTES} ? */
    public static boolean javaTypeNameTooLong(String name) {
        return name.getBytes(StandardCharsets.UTF_8).length > MAX_JAVA_TYPE_NAME_BYTES;
    }

    /**
     * Le nom de type contient-il un caractère « ignorable » d'identifiant (U+0000, autres
     * caractères de contrôle, caractères de format invisibles) ? Java les admet dans un
     * identifiant, mais le nom devient un nom de fichier : avec U+0000, l'archive du dépôt était
     * refusée par le démon (502, tentative supprimée) ou le nom tronqué au NUL (fichier sans
     * extension, « Aucun fichier de code soumis »).
     */
    public static boolean javaTypeNameUnsafe(String name) {
        return name.chars().anyMatch(Character::isIdentifierIgnorable);
    }

    /**
     * Nom du type qui impose le nom de fichier (cf. {@link #javaFileName}), ou {@code null} si le
     * source ne déclare aucun type de premier niveau. Non borné en longueur.
     */
    public static String javaTypeName(String source) {
        source = withoutCommentsOrLiterals(source == null ? "" : source);
        Matcher m = JAVA_TYPE_DECL.matcher(source);
        String firstTopLevel = null;
        int depth = 0;
        int scanned = 0;
        while (m.find()) {
            for (; scanned < m.start(); scanned++) {
                char c = source.charAt(scanned);
                if (c == '{') {
                    depth++;
                } else if (c == '}' && depth > 0) {
                    depth--;
                }
            }
            if (depth != 0) {
                continue;
            }
            if (PUBLIC_MOD.matcher(m.group(1)).find()) {
                return m.group(2);
            }
            if (firstTopLevel == null) {
                firstTopLevel = m.group(2);
            }
        }
        return firstTopLevel;
    }

    private static String jsonString(String value) {
        if (value == null) {
            return "\"\"";
        }
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '"' -> sb.append("\\\"");
                case '\\' -> sb.append("\\\\");
                case '\n' -> sb.append("\\n");
                case '\r' -> sb.append("\\r");
                case '\t' -> sb.append("\\t");
                default -> {
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
                }
            }
        }
        return sb.append('"').toString();
    }
}
