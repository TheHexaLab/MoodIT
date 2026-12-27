package com.moodit.core_service.service;

import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Lecture du verdict d'UN cas sondé contre le code de départ (#116) : le harnais est-il CASSÉ,
 * preuve à l'appui ? FONCTIONS PURES (testées). Portage de la règle BLOQUANT de
 * {@code deploy/check-compiled-harnesses.py} (classify, classify_proxied), qui contrôle les
 * questions déjà en base : garder les deux en accord.
 *
 * <p>Seule une preuve bloque la publication — un vrai diagnostic du compilateur contre l'API du
 * code de départ, ou un refus « Nom réservé » déterministe. Tout le reste (code de départ qui ne
 * compile pas seul, squelette à compléter, outil tué, détail inconnu) ne prouve rien : la
 * publication passe, comme le « À VÉRIFIER » du script.
 */
public final class HarnessProbeClassifier {

    private HarnessProbeClassifier() {}

    public static final Set<String> COMPILED_LANGUAGES = Set.of("Java", "C", "C++", "C#", "Go", "Rust");
    public static final Set<String> PROXIED_LANGUAGES = Set.of("Python", "JavaScript", "TypeScript", "Bash");

    static final String HARNESS_BUILD_ERROR = "Le harnais ne compile pas";
    static final String HARNESS_BUILD_ABORTED = "Le harnais n'a pas fini de compiler";
    static final String TOOL_ABORTED = "Un outil de la notation n'a pas abouti";
    static final String RESERVED_NAME = "Nom réservé : « ";

    /** Compilateur TUÉ sous son pilote (gcc, g++, go build sortent en 1) : pas un diagnostic. */
    static final Pattern TOOL_KILLED = Pattern.compile(
            "^(?:gcc|g\\+\\+|cc|c\\+\\+): fatal error: Killed signal terminated program [\\w+.-]+$"
            + "|^(?:[ \\t]*= note: )?collect2: fatal error: [\\w+.-]+ terminated with signal 9 \\[Killed\\]$"
            + "|^[\\w./-]+: /\\S+/pkg/tool/\\w+/(?:compile|link|asm): signal: killed$",
            Pattern.MULTILINE | Pattern.UNICODE_CHARACTER_CLASS);

    private static final String Q = "[`'‘’\"]";
    /** Nom introuvable d'après le diagnostic de chaque compilateur (cf. le script). */
    static final Pattern UNDEFINED_NAME = Pattern.compile(
            "symbol:\\s+(?:method|variable|class|constructor)\\s+(\\w+)"
            + "|implicit declaration of function " + Q + "(\\w+)"
            + "|" + Q + "(\\w+)" + Q + " was not declared in this scope"
            + "|undefined reference to " + Q + "(\\w+)"
            + "|does not contain a definition for " + Q + "(\\w+)"
            + "|The name " + Q + "(\\w+)" + Q + " does not exist"
            + "|undefined: (\\w+)"
            + "|cannot find (?:function|value|struct|type) " + Q + "(\\w+)"
            + "|has no member named " + Q + "(\\w+)"
            + "|has no field or method (\\w+)"
            + "|The type or namespace name " + Q + "(\\w+)"
            + "|no (?:method|function or associated item|associated item) named " + Q + "(\\w+)"
            + "|no field " + Q + "(\\w+)" + Q + " on type"
            + "|use of undeclared type " + Q + "(\\w+)",
            Pattern.UNICODE_CHARACTER_CLASS);

    private static final Pattern COMMENT = Pattern.compile("/\\*.*?\\*/|//[^\\n]*", Pattern.DOTALL);

    /**
     * Diagnostic qui PROUVE que le harnais est cassé, ou {@code null}. {@code language} est le nom
     * du langage de la question ; un langage ni compilé ni à mandataires ne bloque jamais, ni une
     * question sans code de départ (l'étudiant écrit toute l'API : rien n'est prouvé).
     */
    public static String blockingDiagnostic(String language, String startCode, boolean passed, String detail) {
        if (passed || language == null || startCode == null || startCode.isBlank()) return null;
        String text = detail == null ? "" : detail;
        if (PROXIED_LANGUAGES.contains(language)) {
            return text.contains(RESERVED_NAME) ? text : null;
        }
        if (!COMPILED_LANGUAGES.contains(language)) return null;
        if (text.startsWith(HARNESS_BUILD_ABORTED) || text.startsWith(TOOL_ABORTED)) return null;
        if (!text.startsWith(HARNESS_BUILD_ERROR)) return null;
        int newline = text.indexOf('\n');
        String diagnostic = newline < 0 ? "" : text.substring(newline + 1).strip();
        // Sans diagnostic, ou quand le harnais appelle ce que le code de départ ne contient pas
        // (squelette à compléter), rien ne prouve que le harnais est faux.
        if (diagnostic.isEmpty() || hasNameMissingFromStartCode(diagnostic, startCode)) return null;
        if (TOOL_KILLED.matcher(diagnostic).find()) return null;
        return text;
    }

    /** Un nom introuvable pour le compilateur est-il ABSENT du code de départ (hors commentaires) ? */
    static boolean hasNameMissingFromStartCode(String diagnostic, String startCode) {
        String code = COMMENT.matcher(startCode == null ? "" : startCode).replaceAll(" ");
        Matcher m = UNDEFINED_NAME.matcher(diagnostic);
        while (m.find()) {
            for (int g = 1; g <= m.groupCount(); g++) {
                String name = m.group(g);
                if (name == null) continue;
                Pattern word = Pattern.compile("\\b" + Pattern.quote(name) + "\\b",
                        Pattern.UNICODE_CHARACTER_CLASS);
                if (!word.matcher(code).find()) return true;
            }
        }
        return false;
    }
}
