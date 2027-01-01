// Inventaire de l'API Go du code soumis, lu par go/types, et instanciations de génériques
// qu'emploie le noteur (#116).
//
// Lancé par le superviseur dans un processus à part : sous l'UID étudiant pour le code soumis
// (rien n'y est exécuté — go/types ANALYSE le texte sans le compiler ni le lancer), sous celui
// du noteur pour la découverte. La sortie JSON est VALIDÉE par le superviseur avant tout usage.
//
// Usage : go_api --api <dossier du paquet> ; go_api --discover <noteur.go>
package main

import (
	"go/build"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/constant"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Type écrit tel que le noteur et le serveur l'écrivent : sans qualificatif pour le paquet
// soumis (main), alias `moodit_p_<chemin>` pour un paquet de la bibliothèque.
func qualifier(main *types.Package, used map[string]bool) types.Qualifier {
	return func(p *types.Package) string {
		if p == main || p.Path() == "main" {
			return ""
		}
		used[p.Path()] = true
		return alias(p.Path())
	}
}

func alias(path string) string {
	r := strings.NewReplacer("/", "_", ".", "_", "-", "_")
	return "moodit_p_" + r.Replace(path)
}

type Field struct {
	Name     string `json:"name"`
	Type     string `json:"type"`
	Embedded bool   `json:"embedded"`
	Tag      string `json:"tag"`
}

type Func struct {
	Name     string   `json:"name"`
	TParams  []TParam `json:"tparams"`
	Params   []string `json:"params"`
	Results  []string `json:"results"`
	Variadic bool     `json:"variadic"`
	Ptr      bool     `json:"ptr"`
	// Méthode d'un type générique : paramètres de type du RECEVEUR, sous les noms que la
	// méthode leur donne (`func (p *Pile[E]) …`).
	RecvTParams []string `json:"recv_tparams"`
}

type TParam struct {
	Name       string `json:"name"`
	Constraint string `json:"constraint"`
}

type Type struct {
	Name       string   `json:"name"`
	TParams    []TParam `json:"tparams"`
	Kind       string   `json:"kind"`       // struct, interface, other
	Underlying string   `json:"underlying"` // type sous-jacent écrit (paramètres de type par leur nom)
	Fields     []Field  `json:"fields"`
	Methods    []Func   `json:"methods"`   // méthodes DÉCLARÉES (les promues viennent de l'embarquement)
	Alias      bool     `json:"alias"`
	Comparable bool     `json:"comparable"`
	// Interface à ensemble de types (`~int | ~float64`) : contrainte seulement, ni valeur ni
	// type dynamique possible (le superviseur ne l'enregistre pas au fil).
	Constraint bool `json:"constraint"`
}

type Value struct {
	Name  string `json:"name"`
	Type  string `json:"type"`
	Value string `json:"value"` // constante : valeur exacte (go/constant) ; variable : ""
	Const bool   `json:"const"`
}

type Inventory struct {
	Errors    []string `json:"errors"`
	Types     []Type   `json:"types"`
	Functions []Func   `json:"functions"`
	Values    []Value  `json:"values"`
	Imports   []string `json:"imports"`
	TopNames  []string `json:"top_names"`
	// Fichiers que `go build` écarte (contrainte de build, import "C" avec cgo coupé) : ni lus
	// ici, ni compilés — le superviseur le dit à l'étudiant.
	Excluded []string `json:"excluded"`
}

func signature(sig *types.Signature, q types.Qualifier) ([]string, []string, bool) {
	var ps, rs []string
	for i := 0; i < sig.Params().Len(); i++ {
		t := sig.Params().At(i).Type()
		if sig.Variadic() && i == sig.Params().Len()-1 {
			t = t.(*types.Slice).Elem()
		}
		ps = append(ps, types.TypeString(t, q))
	}
	for i := 0; i < sig.Results().Len(); i++ {
		rs = append(rs, types.TypeString(sig.Results().At(i).Type(), q))
	}
	return ps, rs, sig.Variadic()
}

func tparams(list *types.TypeParamList, q types.Qualifier) []TParam {
	var out []TParam
	for i := 0; list != nil && i < list.Len(); i++ {
		p := list.At(i)
		out = append(out, TParam{p.Obj().Name(), types.TypeString(p.Constraint(), q)})
	}
	return out
}

// Constante non typée : type vide (le noteur la déclare non typée, comme le code soumis).
func typeOfConst(o *types.Const, q types.Qualifier) string {
	if b, ok := o.Type().(*types.Basic); ok && b.Info()&types.IsUntyped != 0 {
		return ""
	}
	return types.TypeString(o.Type(), q)
}

// Valeur EXACTE d'une constante, en expression Go constante du même genre : un flottant reste un
// flottant (`2.0` n'est pas `2`), une rune une rune, une division rationnelle reste exacte.
func exactNumber(v constant.Value) string {
	if v.Kind() == constant.Int {
		return v.ExactString()
	}
	n, d := constant.Num(v), constant.Denom(v)
	if n.Kind() != constant.Int || d.Kind() != constant.Int {
		return v.String()
	}
	return "(" + n.ExactString() + ".0 / " + d.ExactString() + ".0)"
}

func exact(o *types.Const) string {
	v := o.Val()
	b, _ := o.Type().Underlying().(*types.Basic)
	switch v.Kind() {
	case constant.Bool:
		if constant.BoolVal(v) {
			return "(0 == 0)"
		}
		return "(0 != 0)"
	case constant.String:
		return v.ExactString()
	case constant.Int:
		if b != nil && b.Kind() == types.UntypedRune {
			return "('\\x00' + " + v.ExactString() + ")"
		}
		if b != nil && b.Info()&(types.IsFloat|types.IsComplex) != 0 {
			return "(" + v.ExactString() + ".0)"
		}
		return v.ExactString()
	case constant.Float:
		return exactNumber(v)
	case constant.Complex:
		return "(" + exactNumber(constant.ToFloat(constant.Real(v))) + " + " +
			exactNumber(constant.ToFloat(constant.Imag(v))) + "*1i)"
	}
	return v.String()
}

func check(paths []string) (*types.Package, *types.Info, []*ast.File, *token.FileSet, []string) {
	fset := token.NewFileSet()
	var files []*ast.File
	var errs []string
	for _, p := range paths {
		f, err := parser.ParseFile(fset, p, nil, parser.SkipObjectResolution)
		if err != nil {
			errs = append(errs, err.Error())
		}
		if f != nil {
			files = append(files, f)
		}
	}
	info := &types.Info{Instances: map[*ast.Ident]types.Instance{}, Types: map[ast.Expr]types.TypeAndValue{}}
	conf := types.Config{Importer: importer.ForCompiler(fset, "source", nil),
		Error: func(e error) {
			if len(errs) < 20 {
				errs = append(errs, e.Error())
			}
		}}
	pkg, _ := conf.Check("main", fset, files, info)
	return pkg, info, files, fset, errs
}

// Fichier cgo (`import "C"`) : `go build` l'écarte avec CGO_ENABLED=0, ce que MatchFile ne
// voit pas (il ne lit que les contraintes `//go:build` et le nom du fichier).
func importsC(path string) bool {
	f, err := parser.ParseFile(token.NewFileSet(), path, nil, parser.ImportsOnly)
	if err != nil || f == nil {
		return false
	}
	for _, im := range f.Imports {
		if im.Path != nil && im.Path.Value == "\"C\"" {
			return true
		}
	}
	return false
}

func api(dir string) Inventory {
	var paths, excluded []string
	// Les fichiers que `go build` retiendrait, avec le même environnement (CGO_ENABLED=0).
	ctx := build.Default
	ctx.CgoEnabled = false
	entries, _ := os.ReadDir(dir)
	for _, e := range entries {
		if strings.HasSuffix(e.Name(), ".go") && !strings.HasSuffix(e.Name(), "_test.go") {
			if ok, err := ctx.MatchFile(dir, e.Name()); (err == nil && !ok) || importsC(filepath.Join(dir, e.Name())) {
				excluded = append(excluded, e.Name())
				continue
			}
			paths = append(paths, filepath.Join(dir, e.Name()))
		}
	}
	sort.Strings(paths)
	pkg, _, _, _, errs := check(paths)
	inv := Inventory{Errors: errs, Excluded: excluded}
	used := map[string]bool{}
	q := qualifier(pkg, used)
	scope := pkg.Scope()
	for _, name := range scope.Names() {
		obj := scope.Lookup(name)
		inv.TopNames = append(inv.TopNames, name)
		switch o := obj.(type) {
		case *types.TypeName:
			t := Type{Name: name, Alias: o.IsAlias()}
			named, ok := o.Type().(*types.Named)
			if o.IsAlias() || !ok {
				// Alias : son type cible (Go 1.23 écrit sinon le nom de l'alias lui-même, et le
				// miroir devenait `type Entier = Entier`).
				t.Underlying = types.TypeString(types.Unalias(o.Type()), q)
				t.Kind = "other"
				inv.Types = append(inv.Types, t)
				continue
			}
			t.TParams = tparams(named.TypeParams(), q)
			t.Comparable = types.Comparable(named)
			switch u := named.Underlying().(type) {
			case *types.Struct:
				t.Kind = "struct"
				for i := 0; i < u.NumFields(); i++ {
					f := u.Field(i)
					t.Fields = append(t.Fields, Field{f.Name(), types.TypeString(f.Type(), q), f.Embedded(), u.Tag(i)})
				}
			case *types.Interface:
				t.Kind = "interface"
				t.Constraint = !u.IsMethodSet()
			default:
				t.Kind = "other"
			}
			t.Underlying = types.TypeString(named.Underlying(), q)
			for i := 0; i < named.NumMethods(); i++ {
				m := named.Method(i)
				sig := m.Type().(*types.Signature)
				ps, rs, v := signature(sig, q)
				_, ptr := sig.Recv().Type().(*types.Pointer)
				var rtp []string
				for j := 0; sig.RecvTypeParams() != nil && j < sig.RecvTypeParams().Len(); j++ {
					rtp = append(rtp, sig.RecvTypeParams().At(j).Obj().Name())
				}
				t.Methods = append(t.Methods, Func{Name: m.Name(), Params: ps, Results: rs, Variadic: v,
					Ptr: ptr, RecvTParams: rtp})
			}
			inv.Types = append(inv.Types, t)
		case *types.Func:
			sig := o.Type().(*types.Signature)
			ps, rs, v := signature(sig, q)
			inv.Functions = append(inv.Functions, Func{Name: name, TParams: tparams(sig.TypeParams(), q),
				Params: ps, Results: rs, Variadic: v})
		case *types.Const:
			inv.Values = append(inv.Values, Value{name, typeOfConst(o, q), exact(o), true})
		case *types.Var:
			inv.Values = append(inv.Values, Value{name, types.TypeString(o.Type(), q), "", false})
		}
	}
	for p := range used {
		inv.Imports = append(inv.Imports, p)
	}
	sort.Strings(inv.Imports)
	return inv
}

// Instanciations CONCRÈTES des types et fonctions génériques du noteur (ses bouchons portent
// les noms du code soumis), fermées par les signatures et les champs : `Pile[int]` dont une
// méthode rend `Pile[Paire[int]]` amène `Pile[Paire[int]]` et `Paire[int]`. Bornées.
type FuncInst struct {
	Name string   `json:"name"`
	Args []string `json:"args"`
}

type Found struct {
	Errors    []string    `json:"errors"`
	Types     []string    `json:"types"`
	Functions []FuncInst `json:"functions"`
	Imports   []string    `json:"imports"`
	// Types DÉCLARÉS PAR LE HARNAIS employés comme arguments d'un générique du code soumis : le
	// serveur ne les connaît pas, l'instanciation n'y est pas possible.
	Locals []string `json:"locals"`
}

func discover(path string) Found {
	pkg, info, _, _, errs := check([]string{path})
	found := Found{Errors: errs}
	used := map[string]bool{}
	q := qualifier(pkg, used)
	mine := func(obj types.Object) bool {
		return obj != nil && obj.Pkg() == pkg && obj.Parent() == pkg.Scope() &&
			!strings.HasPrefix(obj.Name(), "moodit")
	}
	seen := map[string]bool{}
	locals := map[string]bool{}
	var queue []*types.Named
	concrete := func(t types.Type) bool {
		ok := true
		var walk func(types.Type, int)
		walk = func(t types.Type, d int) {
			if d > 16 {
				ok = false
				return
			}
			switch x := t.(type) {
			case *types.TypeParam:
				ok = false
			case *types.Named:
				if o := x.Obj(); o.Pkg() == pkg && o.Parent() != pkg.Scope() {
					locals[o.Name()] = true
					ok = false
				}
				for i := 0; x.TypeArgs() != nil && i < x.TypeArgs().Len(); i++ {
					walk(x.TypeArgs().At(i), d+1)
				}
			case *types.Pointer:
				walk(x.Elem(), d+1)
			case *types.Slice:
				walk(x.Elem(), d+1)
			case *types.Array:
				walk(x.Elem(), d+1)
			case *types.Map:
				walk(x.Key(), d+1)
				walk(x.Elem(), d+1)
			}
		}
		walk(t, 0)
		return ok
	}
	var note func(types.Type, int)
	note = func(t types.Type, d int) {
		if d > 8 || len(seen) > 200 {
			return
		}
		switch x := t.(type) {
		case *types.Named:
			if x.TypeArgs() != nil && x.TypeArgs().Len() > 0 && mine(x.Obj()) && concrete(x) {
				key := types.TypeString(x, q)
				if !seen[key] {
					seen[key] = true
					found.Types = append(found.Types, key)
					queue = append(queue, x)
				}
			}
			for i := 0; x.TypeArgs() != nil && i < x.TypeArgs().Len(); i++ {
				note(x.TypeArgs().At(i), d+1)
			}
		case *types.Pointer:
			note(x.Elem(), d+1)
		case *types.Slice:
			note(x.Elem(), d+1)
		case *types.Array:
			note(x.Elem(), d+1)
		case *types.Map:
			note(x.Key(), d+1)
			note(x.Elem(), d+1)
		case *types.Signature:
			for i := 0; i < x.Params().Len(); i++ {
				note(x.Params().At(i).Type(), d+1)
			}
			for i := 0; i < x.Results().Len(); i++ {
				note(x.Results().At(i).Type(), d+1)
			}
		}
	}
	fseen := map[string]bool{}
	for id, inst := range info.Instances {
		obj := info.Uses[id]
		if obj == nil {
			obj = pkg.Scope().Lookup(id.Name)
		}
		if !mine(obj) {
			continue
		}
		if _, isFunc := obj.(*types.Func); isFunc {
			var args []string
			ok := true
			for i := 0; i < inst.TypeArgs.Len(); i++ {
				a := inst.TypeArgs.At(i)
				if !concrete(a) {
					ok = false
				}
				args = append(args, types.TypeString(a, q))
				note(a, 1)
			}
			key := id.Name + "[" + strings.Join(args, ", ") + "]"
			if ok && !fseen[key] {
				fseen[key] = true
				found.Functions = append(found.Functions, FuncInst{id.Name, args})
				note(inst.Type, 1)
			}
			continue
		}
		note(inst.Type, 0)
	}
	// Fermeture : champs et méthodes des instanciations trouvées.
	for i := 0; i < len(queue) && i < 200; i++ {
		x := queue[i]
		if s, ok := x.Underlying().(*types.Struct); ok {
			for j := 0; j < s.NumFields(); j++ {
				note(s.Field(j).Type(), 1)
			}
		}
		for j := 0; j < x.NumMethods(); j++ {
			note(x.Method(j).Type(), 1)
		}
	}
	sort.Strings(found.Types)
	for n := range locals {
		found.Locals = append(found.Locals, n)
	}
	sort.Strings(found.Locals)
	for p := range used {
		found.Imports = append(found.Imports, p)
	}
	sort.Strings(found.Imports)
	return found
}

func main() {
	var out any
	switch {
	case len(os.Args) == 3 && os.Args[1] == "--api":
		out = api(os.Args[2])
	case len(os.Args) == 3 && os.Args[1] == "--discover":
		out = discover(os.Args[2])
	default:
		fmt.Fprintln(os.Stderr, "usage : go_api --api <dossier> | --discover <noteur.go>")
		os.Exit(2)
	}
	enc := json.NewEncoder(os.Stdout)
	if err := enc.Encode(out); err != nil {
		os.Exit(1)
	}
}
