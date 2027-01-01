"""Inventaire de l'API C/C++ du code soumis, lu par clang (libclang), et instanciations de
templates qu'emploie le noteur (#116).

Lancé par le superviseur dans un processus à part (`python3 -I cpp_api.py …`) : sous l'UID
étudiant pour le code soumis (rien n'y est exécuté — clang ANALYSE le texte, préprocesseur
compris, sans le compiler ni le lancer), sous celui du noteur pour la découverte. La sortie
JSON est VALIDÉE par le superviseur (CppModel) avant tout usage : seuls des noms et des
références de type en sortent, jamais du texte du code soumis.

Usage : cpp_api.py --api <fichier> c|cpp ; cpp_api.py --discover <noteur.cpp>"""
import glob
import json
import re
import sys

import clang.cindex as ci

K = ci.CursorKind
T = ci.TypeKind

BUILTIN = {
    T.INT: "int", T.LONG: "long", T.LONGLONG: "long long", T.SHORT: "short",
    T.UINT: "unsigned int", T.ULONG: "unsigned long", T.ULONGLONG: "unsigned long long",
    T.USHORT: "unsigned short", T.DOUBLE: "double", T.FLOAT: "float", T.BOOL: "bool",
    T.CHAR_S: "char", T.CHAR_U: "char", T.SCHAR: "signed char", T.UCHAR: "unsigned char",
    T.VOID: "void", T.LONGDOUBLE: "long double",
}

BUILTIN_NAMES = frozenset(BUILTIN.values())
STD_EXCEPTIONS = ("out_of_range", "invalid_argument", "length_error", "domain_error",
                  "range_error", "overflow_error", "underflow_error", "logic_error",
                  "runtime_error", "exception")
# Profondeur maximale d'un type (pointeurs, arguments de template) et d'une imbrication (espaces
# de noms, classes) : au-delà, l'entrée est écartée, la récursion de Python n'est jamais épuisée.
MAX_DEPTH = 16
# Profondeur maximale de l'arbre du harnais parcouru par --discover (expressions imbriquées).
MAX_WALK_DEPTH = 400
RECORDS = (K.CLASS_DECL, K.STRUCT_DECL, K.CLASS_TEMPLATE, K.UNION_DECL)


_PRETTY = []


def pretty(cursor):
    """Déclaration affichée par clang (clang_getCursorPrettyPrinted, absente des liaisons
    Python de l'image) ; None si l'API manque."""
    import ctypes
    lib = ci.conf.lib
    if not _PRETTY:
        try:
            lib.clang_getCursorPrintingPolicy.argtypes = [ci.Cursor]
            lib.clang_getCursorPrintingPolicy.restype = ctypes.c_void_p
            lib.clang_PrintingPolicy_setProperty.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint]
            lib.clang_getCursorPrettyPrinted.argtypes = [ci.Cursor, ctypes.c_void_p]
            lib.clang_getCursorPrettyPrinted.restype = ci._CXString
            lib.clang_PrintingPolicy_dispose.argtypes = [ctypes.c_void_p]
            _PRETTY.append(True)
        except AttributeError:
            _PRETTY.append(False)
    if not _PRETTY[0]:
        return None
    policy = lib.clang_getCursorPrintingPolicy(cursor)
    try:
        # IncludeTagDefinition (3) : 0 ; TerseOutput (17) : sans corps ; FullyQualifiedName (25).
        for prop, value in ((3, 0), (17, 1), (25, 1)):
            lib.clang_PrintingPolicy_setProperty(policy, prop, value)
        return ci._CXString.from_result(lib.clang_getCursorPrettyPrinted(cursor, policy))
    finally:
        lib.clang_PrintingPolicy_dispose(policy)


def merge_builtin_words(toks):
    """Mots d'un type de base écrit en plusieurs mots (`unsigned int`, `long long`, `long int`…)
    réunis en son nom de BUILTIN. FONCTION PURE."""
    merged = []
    for tk in toks:
        if merged and merged[-1] in ("unsigned", "signed", "long", "short", "unsigned long",
                                     "long long", "unsigned short", "unsigned long long",
                                     "signed char", "signed long", "signed short",
                                     "signed long long") \
                and tk in ("int", "long", "short", "char", "double"):
            merged[-1] = merged[-1] + " " + tk
        else:
            merged.append(tk)
    canon = {"unsigned": "unsigned int", "signed": "int", "long int": "long",
             "unsigned long int": "unsigned long", "long long int": "long long",
             "unsigned long long int": "unsigned long long", "short int": "short",
             "unsigned short int": "unsigned short", "signed int": "int", "signed long": "long",
             "signed short": "short", "signed long long": "long long",
             "signed long int": "long", "signed short int": "short",
             "signed long long int": "long long"}
    return [canon.get(t, t) for t in merged]


def explicit(c):
    """Le mot-clé `explicit` précède-t-il le nom (lexeur de clang, jusqu'à la parenthèse) ?"""
    for tok in c.get_tokens():
        if tok.spelling == "(":
            return False
        if tok.spelling == "explicit":
            return True
    return False


def ref_qualified(c):
    """Méthode qualifiée `&` ou `&&` (`int get() &&`) ? Le bouchon ne reproduit pas la
    qualification : le nom est rapporté (qual_pairs, réussites contre-vérifiées)."""
    try:
        return c.type.get_ref_qualifier().value != 0
    except (AttributeError, ValueError):
        return False


class Inv:
    def __init__(self, main):
        self.spellings = {}
        self.main = main
        self.ids = {}
        self.types = []
        self.functions = []
        self.usings = []
        self.top_names = []
        self.top_types = []
        self.inline_ns = []
        # Formes de recherche de nom que les bouchons ne reproduisent pas (run_c_rpc
        # contre-vérifie alors les réussites) : amie, `using` dans un espace, surcharge non
        # publique (noms).
        self.risks = {"friend": False, "ns_using": False, "nonpublic": [], "dropped": []}
        # Portée LEXICALE de la déclaration en cours (espaces de noms, puis classes englobantes) :
        # clang écrit un type dépendant sans qualificatif (`Boite<T>` dans `namespace a`), relu
        # de la portée la plus proche à la plus lointaine (ref_dependent), comme en C++.
        self.where = []

    def mine(self, c):
        loc = c.location
        return loc.file is not None and loc.file.name == self.main

    def type_id(self, decl):
        decl = decl.canonical
        key = decl.hash
        if key not in self.ids:
            self.ids[key] = None
        return key

    def ref(self, t, tparams, depth=0):
        """Référence de type transportable, ou None. Profondeur BORNÉE (MAX_DEPTH) : `int ****…`
        sur mille niveaux épuisait la pile de Python, et l'inventaire avec elle."""
        if depth > MAX_DEPTH:
            return None
        kind = t.kind
        if kind == T.LVALUEREFERENCE:
            inner = self.ref(t.get_pointee(), tparams, depth + 1)
            if inner is None:
                return None
            return ["cref" if t.get_pointee().is_const_qualified() else "ref", inner]
        if kind == T.RVALUEREFERENCE:
            inner = self.ref(t.get_pointee(), tparams, depth + 1)
            return None if inner is None else ["rref", inner]
        if kind == T.POINTER:
            pointee = t.get_pointee()
            if pointee.kind in (T.CHAR_S, T.CHAR_U) and pointee.is_const_qualified():
                return ["cstr"]
            inner = self.ref(pointee, tparams, depth + 1)
            if inner is None:
                return None
            # Pointeur vers un scalaire CONST (`const int *t`, tableau en lecture) : « cptr », le
            # bouchon garde le const (un tableau const du harnais s'y passe).
            if isinstance(inner, str) and pointee.is_const_qualified():
                return ["cptr", inner]
            return ["ptr", inner]
        if kind in (T.ELABORATED, T.TYPEDEF, T.AUTO):
            canon = t.get_canonical()
            if canon.kind == T.UNEXPOSED or canon == t:
                return self.ref_named(t, tparams, depth)
            return self.ref(canon, tparams, depth + 1)
        if kind in BUILTIN:
            return BUILTIN[kind]
        if kind == T.UNEXPOSED or kind == T.RECORD or kind == T.ENUM:
            return self.ref_named(t, tparams, depth)
        return None

    def ref_named(self, t, tparams, depth=0):
        spelling = t.get_canonical().spelling.replace("const ", "")
        if spelling in ("std::basic_string<char>", "std::string",
                        "std::basic_string<char, std::char_traits<char>, std::allocator<char>>"):
            return "string"
        if spelling.startswith("type-parameter-"):
            depth, index = spelling[len("type-parameter-"):].split("-")
            return ["tp", int(depth), int(index)]
        decl = t.get_declaration()
        if decl.kind == K.NO_DECL_FOUND:
            return self.ref_dependent(spelling, tparams)
        if not self.mine(decl):
            return None
        tmpl = decl
        args = []
        n = t.get_num_template_arguments()
        if n < 0 and "<" in spelling:
            # Nom de classe INJECTÉ (`const Box &` dans le corps de `template <class T> struct
            # Box`) : clang le rend `Box<T>` sur la déclaration du patron (STRUCT_DECL, sans
            # arguments lisibles). Rendu sans arguments, il faisait planter le superviseur
            # (argument manquant, cpp_full_args) sur tout cas qui instancie le template : relu
            # sur l'écriture, comme un template de classe.
            return self.ref_dependent(spelling, tparams, head=self.usr(decl))
        if decl.kind == K.CLASS_TEMPLATE:
            # Tête par son USR (clang l'écrit sans qualificatif, `Boite<T>` pour `a::Boite`
            # comme pour `::Boite`) ; les arguments, eux, sont écrits qualifiés.
            return self.ref_dependent(spelling, tparams, head=self.usr(decl))
        if n > 0:
            special = ci.conf.lib.clang_getSpecializedCursorTemplate(decl)
            for i in range(n):
                at = t.get_template_argument_type(i)
                if at.kind == T.INVALID:
                    # Argument VALEUR (`Pile<int, 4>`) : relu sur l'écriture du type.
                    head = self.usr(special) if special and not special.kind.is_invalid() else None
                    return self.ref_dependent(spelling, tparams, head=head)
                a = self.ref(at, tparams, depth + 1)
                if a is None:
                    return None
                args.append(a)
            if special and not special.kind.is_invalid():
                tmpl = special
        return ["t", self.usr(tmpl), args]

    def ref_dependent(self, spelling, tparams, head=None, lexical=False):
        """Type DÉPENDANT d'un template (`Pile<T, N>` dans Pile) : relu sur son écriture, nom par
        nom parmi les types de l'inventaire et les paramètres du template. clang écrit les
        ARGUMENTS qualifiés (`Paire<q::N, …>`, `N` pour `::N`) : recherche exacte ; seule la tête
        est nue — `head` (USR connu) ou, à défaut, recherche par portée. `lexical` : texte écrit
        par l'étudiant (défaut de template), recherche par portée pour chaque nom."""
        toks, i = [], 0
        while i < len(spelling):
            ch = spelling[i]
            if ch.isspace():
                i += 1
            elif ch in "<>,":
                toks.append(ch); i += 1
            elif ch.isalnum() or ch in "_:-":
                j = i
                while j < len(spelling) and (spelling[j].isalnum() or spelling[j] in "_:-"):
                    j += 1
                toks.append(spelling[i:j]); i = j
            else:
                return None
        toks = merge_builtin_words(toks)
        pos = [0]
        by_usr = {t["usr"]: t for t in self.types}

        def chain(t, depth=0):
            outer = by_usr.get(t.get("outer"))
            if outer is None or depth > MAX_DEPTH:
                return list(t["ns"])
            return chain(outer, depth + 1) + [outer["name"]]
        names = {}
        for t in self.types:
            names.setdefault("::".join(chain(t) + [t["name"]]), t["usr"])
        params = [p[1] for p in (tparams or [])]
        where = list(self.where)

        def lookup(name):
            if name.startswith("::"):
                return names.get(name[2:])
            for k in range(len(where), -1, -1):
                found = names.get("::".join(where[:k] + [name]))
                if found is not None:
                    return found
            return None

        def one(depth=0):
            if pos[0] >= len(toks) or depth > MAX_DEPTH:
                raise ValueError
            name = toks[pos[0]]; pos[0] += 1
            if name.lstrip("-").isdigit():
                return ["v", int(name)]
            if name in params:
                return ["tp", 0, params.index(name)]
            if name.startswith("type-parameter-"):
                d, k = name[len("type-parameter-"):].split("-")
                return ["tp", int(d), int(k)]
            if name in BUILTIN_NAMES:
                return name
            if name in ("std::string", "string"):
                return "string"
            if depth == 0 and head is not None:
                usr = head
            elif depth == 0 or lexical:
                usr = lookup(name)
            else:
                usr = names.get(name[2:] if name.startswith("::") else name)
            if usr is None:
                raise ValueError
            args = []
            if pos[0] < len(toks) and toks[pos[0]] == "<":
                pos[0] += 1
                while True:
                    args.append(one(depth + 1))
                    if toks[pos[0]] == ",":
                        pos[0] += 1
                        continue
                    if toks[pos[0]] == ">":
                        pos[0] += 1
                        break
                    raise ValueError
            return ["t", usr, args]
        try:
            r = one()
        except (ValueError, IndexError):
            return None
        return r if pos[0] == len(toks) else None

    def usr(self, c):
        return c.get_usr()

    def params(self, c, tparams):
        out = []
        for p in [ch for ch in c.get_children() if ch.kind == K.PARM_DECL]:
            t = p.type
            # Paramètre TABLEAU (`int t[]`, `int t[3]`) : c'est un pointeur vers l'élément.
            if t.kind in (T.CONSTANTARRAY, T.INCOMPLETEARRAY, T.VARIABLEARRAY):
                elem = t.element_type
                if elem.kind in (T.CHAR_S, T.CHAR_U) and elem.is_const_qualified():
                    r = ["cstr"]
                else:
                    inner = self.ref(elem, tparams)
                    r = None if inner is None else [
                        "cptr" if isinstance(inner, str) and elem.is_const_qualified() else "ptr",
                        inner]
            else:
                r = self.ref(t, tparams)
            if r is None:
                return None
            # Valeur par défaut : un `=` dans la déclaration du paramètre (la taille d'un
            # paramètre tableau, `int t[3]`, est aussi un enfant du curseur).
            has_default = any(tok.spelling == "=" for tok in p.get_tokens())
            out.append([r, has_default])
        return out

    def tparam_default(self, ch, value, previous=()):
        """Argument par défaut d'un paramètre de template, lu par le lexeur de clang : un
        littéral entier, ou un type de l'inventaire ou un paramètre PRÉCÉDENT
        (`template <class T, class U = T>`). None sinon."""
        toks = [t.spelling for t in ch.get_tokens()]
        if "=" not in toks:
            return None
        after = toks[toks.index("=") + 1:]
        if value:
            # Jetons recollés : `- 1` (deux jetons) est -1 ; `true`/`false` valent 1/0.
            text = "".join(after)
            while len(text) > 2 and text[0] == "(" and text[-1] == ")":
                text = text[1:-1]
            if text in ("true", "false"):
                return ["v", int(text == "true")]
            if len(text) == 3 and text[0] == text[2] == "'" and text[1] not in "\\'":
                return ["v", ord(text[1])]
            # Entier décimal, hexadécimal, octal ou binaire, signe compris ; autre chose
            # (`- -1`, recollé en `--1`, une expression) : pas de défaut, sans planter.
            text = text.rstrip("uUlL")
            digits = text.lstrip("+-")
            if len(digits) > 1 and digits[0] == "0" and digits.isdigit():
                text = text[:len(text) - len(digits)] + "0o" + digits[1:]   # octal C++ `010`
            try:
                return ["v", int(text, 0)]
            except ValueError:
                return None
        # `A<int>>` : le lexeur rend `>>` d'un seul jeton, chevron fermant de la LISTE compris.
        if after and after[-1] == ">>" and \
                sum(t.count(">") for t in after) > sum(t.count("<") for t in after):
            after = after[:-1] + [">"]
        # Espaces GARDÉS (`unsigned int`, `long long` : mots recollés par ref_dependent).
        rest = re.sub(r"\s*::\s*", "::", " ".join(after)).replace(
            "std::basic_string < char >", "std::string")
        return self.ref_dependent(rest, list(previous), lexical=True) if rest else None

    def tparams_of(self, c):
        out = []
        for ch in c.get_children():
            # 5e élément : le paramètre A un défaut, même non représentable (`class C =
            # std::less<T>`, `int N = sizeof(T)`) — le bouchon en écrit un opaque.
            written = "=" in [t.spelling for t in ch.get_tokens()]
            if ch.kind == K.TEMPLATE_TYPE_PARAMETER:
                out.append(["type", ch.spelling, None, self.tparam_default(ch, False, out), written])
            elif ch.kind == K.TEMPLATE_NON_TYPE_PARAMETER:
                r = BUILTIN.get(ch.type.kind)
                if r is None:
                    return None
                out.append(["value", ch.spelling, r, self.tparam_default(ch, True), written])
            elif ch.kind == K.TEMPLATE_TEMPLATE_PARAMETER:
                return None
        return out

    def function(self, c, ns, tparams):
        ps = self.params(c, tparams)
        if ps is None:
            return None
        ret = self.ref(c.result_type, tparams)
        if ret is None:
            return None
        tps = self.tparams_of(c) if c.kind == K.FUNCTION_TEMPLATE else []
        if tps is None:
            return None
        return {"name": c.spelling, "ret": ret, "params": ps, "tparams": tps,
                "variadic": c.type.is_function_variadic() if c.type.kind == T.FUNCTIONPROTO else False}

    def record(self, c, ns, outer, depth=0):
        if depth > MAX_DEPTH:
            return
        saved = self.where
        # Imbriquée : dans la portée de la classe englobante (en cours) ; sinon son espace.
        self.where = (list(saved) if outer is not None else list(ns)) + [c.spelling]
        try:
            self.record_in(c, ns, outer, depth)
        finally:
            self.where = saved

    def record_in(self, c, ns, outer, depth):
        tps = self.tparams_of(c) if c.kind == K.CLASS_TEMPLATE else []
        entry = {"usr": self.usr(c), "name": c.spelling, "ns": list(ns), "outer": outer,
                 "kind": "struct" if c.kind == K.STRUCT_DECL else
                 ("union" if c.kind == K.UNION_DECL else "class"),
                 "tparams": tps, "bases": [], "ctors": [], "methods": [], "fields": [],
                 "member_usings": [],
                 "abstract": False, "final": False, "polymorphic": False,
                 "deleted": [], "has_user_ctor": False}
        if tps is None:
            entry["skip"] = True
        # Écriture qualifiée du type (trait `noexcept` du déplacement, move_traits) : types
        # ordinaires seulement — un template dépend de ses arguments.
        if c.kind != K.CLASS_TEMPLATE and "(anonymous" not in c.type.spelling:
            self.spellings[len(self.types)] = c.type.spelling
        self.types.append(entry)
        for ch in c.get_children():
            pub = ch.access_specifier == ci.AccessSpecifier.PUBLIC
            if ch.kind == K.CXX_BASE_SPECIFIER:
                r = self.ref(ch.type, tps)
                spelled = ch.type.get_canonical().spelling
                if r is None and spelled.startswith("std::") and spelled[5:] in STD_EXCEPTIONS:
                    r = ["std", spelled[5:]]
                # Accès et virtualité de CHAQUE base (privée comprise) : les bouchons reproduisent
                # la hiérarchie telle quelle, la recherche des noms du harnais est alors celle du
                # code soumis (losanges, domination, `using` sur une base privée).
                # (libclang 19 n'expose pas is_virtual_base en Python : le mot-clé est lu dans les
                # jetons du spécificateur, `public virtual A`.)
                virtual = (ch.is_virtual_base() if hasattr(ch, "is_virtual_base")
                           else any(x.spelling == "virtual" for x in ch.get_tokens()))
                entry["bases"].append([r, ACCESS.get(ch.access_specifier, "private"), virtual])
            elif ch.kind == K.USING_DECLARATION:
                # `using Base::membre;` (ou `using Base::Base;`, constructeurs hérités) : la base
                # désignée est le DERNIER type qualifiant, avant le nom.
                refs = [x for x in ch.get_children() if x.kind == K.TYPE_REF]
                if refs:
                    base = self.ref(refs[0].type if ch.spelling == c.spelling else refs[-1].type, tps)
                    if base is not None:
                        entry["member_usings"].append({
                            "base": base, "name": ch.spelling,
                            "access": ACCESS.get(ch.access_specifier, "private"),
                            "ctor": ch.spelling == c.spelling})
            elif ch.kind == K.CXX_FINAL_ATTR:
                entry["final"] = True
            elif ch.kind == K.FRIEND_DECL:
                self.risks["friend"] = True
            elif ch.kind in (K.CONSTRUCTOR,):
                entry["has_user_ctor"] = True
                # Déplacement / copie DÉCLARÉS, et `noexcept` du déplacement : std::vector déplace
                # à la réallocation seulement s'il est noexcept, sinon il copie — le bouchon doit
                # faire le même choix. True/False connus ; None (`= default`, `noexcept(expr)`) :
                # inconnu, réussites contre-vérifiées.
                if ch.is_move_constructor():
                    entry["move_user"] = True
                    spec = ch.exception_specification_kind
                    entry["move_nothrow"] = (
                        None if ch.is_default_method() else
                        True if spec in (ci.ExceptionSpecificationKind.BASIC_NOEXCEPT,
                                         ci.ExceptionSpecificationKind.DYNAMIC_NONE)
                        else False if spec == ci.ExceptionSpecificationKind.NONE
                        else None)
                elif ch.is_copy_constructor():
                    entry["copy_user"] = True
                if not pub:
                    self.risks["nonpublic"].append(c.spelling)
                if pub and not ch.is_deleted_method():
                    ps = self.params(ch, tps)
                    if ps is not None:
                        entry["ctors"].append({"params": ps, "copy": ch.is_copy_constructor(),
                                               "move": ch.is_move_constructor(),
                                               "explicit": explicit(ch)})
                elif ch.is_deleted_method():
                    entry["deleted"].append("copy" if ch.is_copy_constructor() else
                                            ("move" if ch.is_move_constructor() else "ctor"))
            elif ch.kind in (K.CXX_METHOD, K.FUNCTION_TEMPLATE, K.CONVERSION_FUNCTION) and (c.kind != K.NAMESPACE):
                if ch.is_virtual_method():
                    entry["polymorphic"] = True
                if ch.is_pure_virtual_method():
                    entry["abstract"] = True
                if not pub:
                    self.risks["nonpublic"].append(ch.spelling)
                    continue
                if ch.kind == K.CXX_METHOD and ch.is_deleted_method():
                    entry["deleted"].append(ch.spelling)
                    continue
                f = self.function(ch, (), tps)
                if f is None:
                    # Écartée (type non représentable) : elle ne masque plus la surcharge de la
                    # base au noteur (`D::f(string_view)` contre `B::f(const char *)`) — nom
                    # rapporté, réussites contre-vérifiées s'il est nommé.
                    self.risks["dropped"].append(ch.spelling)
                    continue
                f.update({"static": ch.is_static_method(), "const": ch.is_const_method(),
                          "virtual": ch.is_virtual_method(),
                          "conversion": ch.kind == K.CONVERSION_FUNCTION,
                          "explicit": explicit(ch), "refq": ref_qualified(ch)})
                entry["methods"].append(f)
            elif ch.kind == K.DESTRUCTOR:
                if ch.is_virtual_method():
                    entry["polymorphic"] = True
                    entry["virtual_dtor"] = True
                if not pub:
                    # Destructeur non public : un harnais qui détruit l'objet compile au noteur
                    # (bouchon, destructeur public) mais pas en vrai — nom du type rapporté.
                    self.risks["nonpublic"].append(c.spelling)
            elif ch.kind == K.FIELD_DECL and pub:
                r = self.ref(ch.type, tps)
                if r is not None:
                    entry["fields"].append({"name": ch.spelling, "type": r,
                                            "const": ch.type.is_const_qualified()})
            elif ch.kind == K.VAR_DECL and pub:
                r = self.ref(ch.type, tps)
                if r is not None:
                    entry["fields"].append({"name": ch.spelling, "type": r, "static": True,
                                            "const": ch.type.is_const_qualified()})
            elif ch.kind in RECORDS and ch.is_definition():
                self.record(ch, ns, self.usr(c), depth + 1)
            elif ch.kind == K.ENUM_DECL:
                self.enum(ch, ns, self.usr(c))
        entry["abstract"] = entry["abstract"] or c.is_abstract_record()

    def enum(self, c, ns, outer):
        self.types.append({"usr": self.usr(c), "name": c.spelling, "ns": list(ns), "outer": outer,
                           "kind": "enum", "scoped": c.is_scoped_enum(),
                           "underlying": BUILTIN.get(c.enum_type.kind),
                           "values": [[e.spelling, e.enum_value] for e in c.get_children()
                                      if e.kind == K.ENUM_CONSTANT_DECL]})

    def scope(self, c, ns, depth=0, anon=False):
        if depth > MAX_DEPTH:
            return
        for ch in c.get_children():
            if not self.mine(ch):
                continue
            if not ns:
                self.top_level(ch)
            if ch.kind == K.NAMESPACE:
                # Espace ANONYME : ses noms sont ceux de l'espace englobant (`f(1)`) — `""` était
                # refusé et le bouchon manquait. Espace `inline` : gardé et noté (inline_ns),
                # recréé `inline` au noteur : `a::f` comme `a::v1::f` compilent.
                if not ch.spelling:
                    self.scope(ch, ns, depth + 1, True)
                    continue
                first = next(iter(ch.get_tokens()), None)
                if first is not None and first.spelling == "inline":
                    if ns + [ch.spelling] not in self.inline_ns:
                        self.inline_ns.append(ns + [ch.spelling])
                self.scope(ch, ns + [ch.spelling], depth + 1, anon)
            elif ch.kind in RECORDS and ch.is_definition():
                self.record(ch, ns, None)
            elif ch.kind == K.ENUM_DECL and ch.is_definition():
                self.enum(ch, ns, None)
            elif ch.kind in (K.FUNCTION_DECL, K.FUNCTION_TEMPLATE):
                if ch.semantic_parent.kind not in (K.TRANSLATION_UNIT, K.NAMESPACE):
                    continue  # définition hors classe d'une méthode
                self.where = list(ns)
                f = self.function(ch, ns, [])
                if f is None:
                    self.risks["dropped"].append(ch.spelling)
                if f is not None:
                    f["ns"] = list(ns)
                    f["defined"] = ch.is_definition()
                    if anon:
                        f["anon"] = True
                    self.functions.append(f)
            elif ch.kind == K.LINKAGE_SPEC:
                self.scope(ch, ns, depth + 1, anon)
            elif ch.kind in (K.USING_DIRECTIVE, K.USING_DECLARATION) and ns:
                self.risks["ns_using"] = True
            elif ch.kind in (K.USING_DIRECTIVE, K.USING_DECLARATION) and not ns:
                # `using namespace outils;` / `using outils::carre;` du code soumis au niveau du
                # fichier : le harnais du programme direct en profite, le noteur aussi.
                refs = [x for x in ch.get_children() if x.kind == K.NAMESPACE_REF]
                q, cur = [], refs[-1].referenced if refs else None
                while cur is not None and cur.kind == K.NAMESPACE and cur.spelling:
                    q.insert(0, cur.spelling)
                    cur = cur.semantic_parent
                if ch.kind == K.USING_DECLARATION:
                    q.append(ch.spelling)
                if q:
                    self.usings.append(["namespace" if ch.kind == K.USING_DIRECTIVE else "decl", q])


ACCESS = {ci.AccessSpecifier.PUBLIC: "public", ci.AccessSpecifier.PROTECTED: "protected",
          ci.AccessSpecifier.PRIVATE: "private"}
TOP_KINDS = (K.FUNCTION_DECL, K.FUNCTION_TEMPLATE, K.VAR_DECL, K.TYPEDEF_DECL,
             K.TYPE_ALIAS_DECL, K.CLASS_TEMPLATE, K.ENUM_DECL) + RECORDS


def top_level_of(inv, ch):
    """Noms DÉCLARÉS au premier niveau du fichier (variables, types, fonctions de tout type,
    énumérateurs non délimités) : le programme direct renomme ceux qui heurtent les en-têtes de
    son harnais (`int y1;` contre <math.h>)."""
    if ch.kind not in TOP_KINDS or not ch.spelling:
        return
    inv.top_names.append(ch.spelling)
    if ch.kind in RECORDS or ch.kind in (K.ENUM_DECL, K.CLASS_TEMPLATE):
        inv.top_types.append(ch.spelling)
    if ch.kind == K.ENUM_DECL and not ch.is_scoped_enum():
        inv.top_names.extend(x.spelling for x in ch.get_children()
                             if x.kind == K.ENUM_CONSTANT_DECL)


Inv.top_level = top_level_of


def std_exceptions(tu):
    """Exceptions de la bibliothèque que le code soumis DÉCLARE (en-têtes qu'il inclut) : le
    serveur, compilé à sa suite sans en-tête, ne peut nommer que celles-là."""
    found = set()

    def visit(c, depth):
        for ch in c.get_children():
            if ch.kind == K.NAMESPACE and depth < 2 and (depth == 0 and ch.spelling == "std" or depth == 1):
                visit(ch, depth + 1)
            elif ch.kind == K.CLASS_DECL and depth >= 1 and ch.spelling in STD_EXCEPTIONS and ch.is_definition():
                found.add(ch.spelling)
    visit(tu.cursor, 0)
    return sorted(found)


def included_lines(tu):
    """Lignes du fichier soumis dont l'`#include` a RÉELLEMENT été suivi par le préprocesseur
    (profondeur 1) : un `#include <windows.h>` sous `#ifdef _WIN32` ou `#if 0` n'y est pas."""
    lines = set()
    for inc in tu.get_includes():
        loc = inc.location
        if inc.depth == 1 and loc.file is not None and loc.file.name == tu.spelling:
            lines.add(loc.line)
    return sorted(lines)[:256]


def move_traits(path, args, inv):
    """`std::is_nothrow_move_constructible_v<T>` de chaque type ordinaire soumis, lu par clang
    (entrée "nt" : True/False ; None = inconnu). std::vector DÉPLACE à la réallocation seulement
    si ce trait est vrai, sinon il copie : le bouchon doit faire le même choix, et son trait
    dépend des bases, des membres et du destructeur, pas du seul déplacement déclaré. Une
    assertion par ligne, ajoutée APRÈS le code soumis : celle qui échoue porte son marqueur
    (trait vrai) ; une autre erreur sur sa ligne (type privé, incomplet) : inconnu."""
    for entry in inv.types:
        entry["nt"] = None
    if not inv.spellings:
        return
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            source = fh.read()
        if not source.endswith("\n"):
            source += "\n"
        base = source.count("\n") + 2      # ligne vide, puis <type_traits>
        order = sorted(inv.spellings)
        extra = "\n#include <type_traits>\n" + "".join(
            'static_assert(!std::is_nothrow_move_constructible_v<%s>, "moodit_nt_%d");\n'
            % (inv.spellings[i], i) for i in order)
        tu = ci.Index.create().parse(path, args=args, unsaved_files=[(path, source + extra)])
        line_of = {base + 1 + k: i for k, i in enumerate(order)}
        failed, broken = set(), set()
        for d in tu.diagnostics:
            if d.severity < ci.Diagnostic.Error or d.location.file is None:
                continue
            i = line_of.get(d.location.line)
            if i is None or d.location.file.name != tu.spelling:
                continue
            m = re.search(r"moodit_nt_(\d+)\b", d.spelling)
            if m and int(m.group(1)) == i and "static assertion failed" in d.spelling:
                failed.add(i)
            else:
                broken.add(i)
        for i in order:
            inv.types[i]["nt"] = None if i in broken else (i in failed)
    except Exception:  # noqa: BLE001 — trait inconnu : réussites contre-vérifiées
        for entry in inv.types:
            entry["nt"] = None


def inventory(path, cpp=True, gcc_dir=None):
    # Corps ANALYSÉS : le type de retour déduit (`auto f(int n) { … }`) n'est connu qu'ainsi.
    args = ["-x", "c++" if cpp else "c", "-std=c++20" if cpp else "-std=gnu17",
            "-Dmain=__moodit_student_main"]
    if gcc_dir:
        args.append("--gcc-install-dir=" + gcc_dir)
    tu = ci.Index.create().parse(path, args=args)
    errors = [str(d) for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]
    inv = Inv(tu.spelling)
    inv.scope(tu.cursor, [])
    if cpp:
        move_traits(path, args, inv)
    return {"errors": errors[:20], "types": inv.types, "functions": inv.functions,
            "usings": inv.usings, "std_exceptions": std_exceptions(tu) if cpp else [],
            "top_names": list(dict.fromkeys(inv.top_names)),
            "top_types": list(dict.fromkeys(inv.top_types)), "inline_ns": inv.inline_ns[:64],
            "include_lines": included_lines(tu),
            "lookup_risks": {"friend": inv.risks["friend"], "ns_using": inv.risks["ns_using"],
                             "nonpublic": list(dict.fromkeys(inv.risks["nonpublic"]))[:256],
                             "dropped": list(dict.fromkeys(inv.risks["dropped"]))[:256]}}


def discover(path, gcc_dir=None):
    """Instanciations de templates qu'emploie le noteur (bouchons + harnais)."""
    args = ["-x", "c++", "-std=c++20"] + (["--gcc-install-dir=" + gcc_dir] if gcc_dir else [])
    tu = ci.Index.create().parse(path, args=args)
    types, funcs = set(), []
    errors = [str(d) for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]

    def note_type(t, depth=0):
        if t is None or t.kind == T.INVALID or depth > MAX_DEPTH:
            return
        c = t.get_canonical()
        while c.kind in (T.POINTER, T.LVALUEREFERENCE, T.RVALUEREFERENCE):
            c = c.get_pointee().get_canonical()
        if c.kind == T.RECORD and c.get_num_template_arguments() > 0:
            types.add(c.spelling.replace("const ", ""))
            for i in range(c.get_num_template_arguments()):
                note_type(c.get_template_argument_type(i), depth + 1)

    def method_template_args(f):
        """Arguments d'une spécialisation de MÉTHODE template, que libclang ne rend pas
        (`get_num_template_arguments` vaut -1 hors fonction libre) : ceux de type DÉDUITS en
        appariant les paramètres du template à ceux de la spécialisation (objets Type de
        clang) ; ceux qui ne se déduisent pas (valeur, type de retour seul) lus dans l'en-tête
        que clang affiche, une valeur ou un type de base seulement. None : rien de lisible ou
        un argument manquant — le noteur n'a alors pas de spécialisation et l'appel part en
        relecture (édition des liens)."""
        tmpl = ci.conf.lib.clang_getSpecializedCursorTemplate(f)
        if tmpl is None or tmpl.kind != K.FUNCTION_TEMPLATE:
            return None
        kinds = [ch.kind for ch in tmpl.get_children()
                 if ch.kind in (K.TEMPLATE_TYPE_PARAMETER, K.TEMPLATE_NON_TYPE_PARAMETER,
                                K.TEMPLATE_TEMPLATE_PARAMETER)]
        if not kinds or K.TEMPLATE_TEMPLATE_PARAMETER in kinds:
            return None
        bound = {}

        def unify(tt, st, depth=0):
            if depth > MAX_DEPTH:
                return
            tt, st = tt.get_canonical(), st.get_canonical()
            m = re.fullmatch(r"(const )?type-parameter-0-(\d+)", tt.spelling)
            if m:
                sp = st.spelling
                if m.group(1):
                    if not sp.startswith("const "):
                        return
                    sp = sp[6:]
                bound.setdefault(int(m.group(2)), sp)
                return
            if tt.kind == st.kind and tt.kind in (T.POINTER, T.LVALUEREFERENCE, T.RVALUEREFERENCE):
                unify(tt.get_pointee(), st.get_pointee(), depth + 1)
                return
            nt = tt.get_num_template_arguments()
            if nt > 0 and nt == st.get_num_template_arguments():
                for i in range(nt):
                    a, b = tt.get_template_argument_type(i), st.get_template_argument_type(i)
                    if a.kind != T.INVALID and b.kind != T.INVALID:
                        unify(a, b, depth + 1)
        tps = [ch.type for ch in tmpl.get_children() if ch.kind == K.PARM_DECL]
        sps = list(f.type.argument_types())
        if len(tps) == len(sps):
            for a, b in zip(tps, sps):
                unify(a, b)
        unify(tmpl.result_type, f.result_type)
        shown = None
        out = []
        for i, kind in enumerate(kinds):
            if kind == K.TEMPLATE_TYPE_PARAMETER and i in bound:
                out.append(bound[i])
                continue
            if shown is None:
                shown = shown_template_args(f)
                if shown is None or len(shown) != len(kinds):
                    return None
            text = shown[i]
            if kind == K.TEMPLATE_NON_TYPE_PARAMETER:
                v = re.fullmatch(r"(-?\d+)[uUlL]*|(true|false)|('(?:[^'\\]|\\.[0-7]*)')", text)
                if not v:
                    return None
                out.append(v.group(1) or v.group(2) or v.group(3))
            elif text in BUILTIN_NAMES:
                out.append(text)
            else:
                return None
        return out

    def shown_template_args(f):
        """Arguments de la spécialisation tels que clang affiche sa déclaration (`template<>
        long r<long, 4000000000U>() const`), découpés au premier niveau. None si illisible."""
        text = pretty(f)
        if text is None:
            return None
        m = re.search(r"(?:^|[\s*&:])" + re.escape(f.spelling) + "<", text)
        if not m:
            return None
        i, depth, cur, parts = m.end(), 1, "", []
        while i < len(text) and depth:
            ch = text[i]
            if ch in "<({[":
                depth += 1
            elif ch in ">)}]":
                depth -= 1
            if depth == 1 and ch == ",":
                parts.append(cur.strip()); cur = ""
            elif depth:
                cur += ch
            i += 1
        if depth:
            return None
        parts.append(cur.strip())
        return parts

    def forwarded_args(call, f):
        """Appel d'un relais de TRANSFERT (cpp_champ_forwarders, paramètre `MooditA...`) : un
        argument au moins est un champ de bouchon, que le relais déballe avant de rappeler le
        relais template — appel que libclang ne montre pas (corps instancié). Les arguments de
        type de chaque relais template de même nom et de même arité sont déduits des types
        des arguments, `Champ<U>` lu `U` : [(nom, args)], vide si rien ne se déduit (l'appel
        part alors sans aiguillage, contre-vérifié). Une déduction de trop est sans danger : le
        serveur ne sert que ce qui convient (cpp_args_fit, requires)."""
        tmpl = ci.conf.lib.clang_getSpecializedCursorTemplate(f)
        if tmpl is None or tmpl.kind != K.FUNCTION_TEMPLATE:
            return None
        first = next((ch for ch in tmpl.get_children() if ch.kind == K.TEMPLATE_TYPE_PARAMETER), None)
        if first is None or first.spelling != "MooditA":
            return None

        def bare(t):
            t = t.get_canonical()
            while t.kind in (T.LVALUEREFERENCE, T.RVALUEREFERENCE):
                t = t.get_pointee().get_canonical()
            sp = t.spelling
            if re.fullmatch(r"(const )?moodit::(base::)?Champ<.*>", sp) and t.get_num_template_arguments() == 1:
                t = t.get_template_argument_type(0).get_canonical()
            return t

        actual = [bare(a.type) for a in call.get_arguments()]
        parent = tmpl.semantic_parent

        def siblings():
            # Un espace de noms est rouvert à chaque déclaration (cpp_ns_wrap) : les relais
            # templates sont dans les AUTRES blocs de même USR, pas dans celui du relais de
            # transfert — `a::id(p.x)` partait sans aiguillage.
            if parent is None:
                return
            if parent.kind != K.NAMESPACE:
                yield from parent.get_children()
                return
            usr = parent.get_usr()

            def blocks(c, depth=0):
                for ch in c.get_children():
                    if ch.kind == K.NAMESPACE and depth < MAX_DEPTH:
                        if ch.get_usr() == usr:
                            yield ch
                        yield from blocks(ch, depth + 1)
            for block in blocks(tu.cursor):
                yield from block.get_children()

        out, seen_cands = [], set()
        for cand in siblings():
            if cand.get_usr() in seen_cands:
                continue
            seen_cands.add(cand.get_usr())
            if cand.kind != K.FUNCTION_TEMPLATE or cand.spelling != f.spelling or cand == tmpl:
                continue
            kinds = [ch.kind for ch in cand.get_children()
                     if ch.kind in (K.TEMPLATE_TYPE_PARAMETER, K.TEMPLATE_NON_TYPE_PARAMETER,
                                    K.TEMPLATE_TEMPLATE_PARAMETER)]
            if not kinds or any(k != K.TEMPLATE_TYPE_PARAMETER for k in kinds):
                continue
            tps = [ch.type for ch in cand.get_children() if ch.kind == K.PARM_DECL]
            if len(tps) != len(actual):
                continue
            bound, ok = {}, [True]

            def unify(tt, st, depth=0):
                if depth > MAX_DEPTH:
                    return
                tt = tt.get_canonical()
                m = re.fullmatch(r"(?:const )?type-parameter-0-(\d+)", tt.spelling)
                if m:
                    sp = re.sub(r"^const ", "", st.get_canonical().spelling)
                    if bound.setdefault(int(m.group(1)), sp) != sp:
                        ok[0] = False
                    return
                st = st.get_canonical()
                if tt.kind == st.kind == T.POINTER:
                    unify(tt.get_pointee(), st.get_pointee(), depth + 1)
                    return
                nt = tt.get_num_template_arguments()
                if nt > 0 and nt == st.get_num_template_arguments():
                    for i in range(nt):
                        a, b = tt.get_template_argument_type(i), st.get_template_argument_type(i)
                        if a.kind != T.INVALID and b.kind != T.INVALID:
                            unify(a, b, depth + 1)
            for a, b in zip(tps, actual):
                a = a.get_canonical()
                if a.kind == T.RVALUEREFERENCE and re.fullmatch(
                        r"type-parameter-0-\d+", a.get_pointee().get_canonical().spelling):
                    # Référence de TRANSFERT (`T &&`) : un champ déballé est une lvalue, T vaut
                    # `int &` et non `int` — rien ne se déduit ici (sans aiguillage, relecture),
                    # jamais `f<int>(int &&)` sur une valeur temporaire qui perd l'écriture.
                    ok[0] = False
                    break
                while a.kind in (T.LVALUEREFERENCE, T.RVALUEREFERENCE):
                    a = a.get_pointee().get_canonical()
                unify(a, b)
            # Paramètre non déduit à DÉFAUT de type de base (`class U = int`) : ce défaut, que
            # clang rend aussi pour un appel direct. Un autre défaut : rien (sans aiguillage).
            tparams = [ch for ch in cand.get_children() if ch.kind == K.TEMPLATE_TYPE_PARAMETER]
            for i, tp in enumerate(tparams):
                if i in bound:
                    continue
                toks = [t.spelling for t in tp.get_tokens()]
                if "=" in toks:
                    text = " ".join(merge_builtin_words(toks[toks.index("=") + 1:]))
                    if text in BUILTIN_NAMES:
                        bound[i] = text
            if ok[0] and len(bound) == len(kinds):
                out.append([bound[i] for i in range(len(kinds))])
        return out

    def walk(c, depth=0):
        if depth > MAX_WALK_DEPTH:
            return
        for ch in c.get_children():
            if ch.location.file is not None and ch.location.file.name != tu.spelling:
                continue
            note_type(ch.type)
            # Membre d'une instanciation nommée seulement en qualificatif (`Usine<int>::f()`) :
            # sa classe est l'instanciation à servir.
            ref = ch.referenced if ch.kind in (K.CALL_EXPR, K.DECL_REF_EXPR, K.MEMBER_REF_EXPR) else None
            if ref is not None and ref.semantic_parent is not None and \
                    ref.semantic_parent.kind in (K.CLASS_DECL, K.STRUCT_DECL, K.CLASS_TEMPLATE):
                note_type(ref.semantic_parent.type)
            if ch.kind == K.CALL_EXPR and ch.referenced is not None:
                f = ch.referenced
                relayed = forwarded_args(ch, f)
                if relayed is not None:
                    q, cur = [f.spelling], f.semantic_parent
                    while cur is not None and cur.kind in (K.NAMESPACE,) + RECORDS:
                        q.insert(0, cur.spelling)
                        cur = cur.semantic_parent
                    for a in relayed:
                        funcs.append(["::".join(q), len(a), a])
                    walk(ch, depth + 1)
                    continue
                n = f.get_num_template_arguments()
                a = method_template_args(f) if f.kind == K.CXX_METHOD else None
                if a is not None:
                    # Méthode template (`l.g<int>(3)`, `L::f(2.5)`) : qualifiée par sa classe.
                    q, cur = [f.spelling], f.semantic_parent
                    while cur is not None and cur.kind in (K.NAMESPACE,) + RECORDS:
                        q.insert(0, cur.spelling)
                        cur = cur.semantic_parent
                    funcs.append(["::".join(q), len(a), a])
                elif n > 0 and f.kind == K.FUNCTION_DECL:
                    q, cur = [f.spelling], f.semantic_parent
                    while cur is not None and cur.kind == K.NAMESPACE:
                        q.insert(0, cur.spelling)
                        cur = cur.semantic_parent
                    a = []
                    for i in range(n):
                        if f.get_template_argument_kind(i) == ci.TemplateArgumentKind.INTEGRAL:
                            a.append(str(f.get_template_argument_value(i)))
                        else:
                            a.append(f.get_template_argument_type(i).get_canonical().spelling)
                    funcs.append(["::".join(q), n, a])
            walk(ch, depth + 1)
    for top in tu.cursor.get_children():
        if top.kind == K.FUNCTION_DECL and top.spelling == "moodit_harnais":
            walk(top)
    return {"errors": errors, "types": sorted(types), "funcs": funcs}


def gcc_install_dir():
    """Dossier de la chaîne GCC de l'image (en-têtes de sa libstdc++) : clang lit le code soumis
    avec les MÊMES en-têtes que g++ le compile."""
    found = sorted(glob.glob("/usr/local/lib/gcc/x86_64-linux-gnu/*"))
    return found[-1] if found else None


def main(argv):
    if len(argv) == 3 and argv[0] == "--api" and argv[2] in ("c", "cpp"):
        result = inventory(argv[1], cpp=argv[2] == "cpp", gcc_dir=gcc_install_dir())
    elif len(argv) == 2 and argv[0] == "--discover":
        result = discover(argv[1], gcc_install_dir())
    else:
        print("usage : cpp_api.py --api <fichier> c|cpp | --discover <noteur.cpp>", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(result))
    return 0


def guarded_main(argv):
    """main, avec une récursion épuisée malgré les bornes (arbre de clang hors norme) rendue en
    échec propre (code 3, message), pas en trace de pile : le superviseur l'envoie en relecture."""
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 4000))
    try:
        return main(argv)
    except RecursionError:
        print("cpp_api.py : code soumis trop profondément imbriqué pour l'analyse", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(guarded_main(sys.argv[1:]))
