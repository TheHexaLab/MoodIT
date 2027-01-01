// Paquet moodit_rt : runtime du chemin RPC Go (#116), copié tel quel dans le module du NOTEUR et
// dans celui du SERVEUR (code soumis). Le fichier généré de chaque côté (bouchons, table des
// entrées) ne fait que nommer les déclarations du code soumis : tout le reste vit ici, dans un
// paquet à part, où aucun nom de premier niveau du code soumis (`func len`, `type error`…) ne
// masque un identifiant prédéclaré.
//
// Le fil transporte un GRAPHE de valeurs guidé par les types statiques (réflexion), champs non
// exportés compris (unsafe). Pointeurs, maps et tableaux sous-jacents des slices sont des NŒUDS
// à numéro PERSISTANT, connus des deux côtés : impairs créés par le noteur, pairs par le serveur,
// gardés vivants (une adresse n'est jamais réutilisée pour un autre nœud). Un nœud est une RÉGION
// de mémoire : un pointeur ou une slice qui vise l'INTÉRIEUR d'une région connue (`&inv.articles[i]`,
// `q = q[1:]`) voyage en « région + décalage », vérifié par les types des deux côtés, et désigne
// la même mémoire chez l'autre. À chaque appel, chaque côté parcourt ce que ses racines atteignent
// (variables du paquet, receveur, arguments, résultats — et, au retour, les nœuds de la requête)
// et n'envoie que ce qui a changé depuis le dernier échange : plage d'octets modifiée pour un type
// sans pointeur, éléments modifiés d'une slice, clés modifiées d'une map. Le noteur réécrit ses
// nœuds EN PLACE : identité des pointeurs, partage, cycles, mutations à travers un pointeur, une
// map ou une slice — la sémantique de valeur et de référence du code soumis, sans poignée, et sans
// retransporter à chaque appel une structure qui grandit (10 000 empilements : O(n) au lieu de
// O(n²)).
package moodit_rt

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"unsafe"
)

// ───────────────────────────── Types nommés au fil ─────────────────────────────

// Types dynamiques transportables dans une interface : ceux du code soumis (et leurs
// instanciations), les scalaires, quelques composés courants et les erreurs de la bibliothèque.
// Même table des deux côtés : les deux fichiers générés l'enregistrent depuis le même inventaire.
// Clé : reflect.Type.String(), identique des deux côtés (paquet `main` de part et d'autre).
var registre = map[string]reflect.Type{}

func Type[T any]() reflect.Type { return reflect.TypeOf((*T)(nil)).Elem() }

// Nom d'un type au fil (clé des instanciations et des méthodes).
func Nom[T any]() string { return Type[T]().String() }

func enregistre(t reflect.Type) {
	if _, ok := registre[t.String()]; !ok {
		registre[t.String()] = t
	}
}

// Enregistre T et *T.
func Enregistre[T any]() {
	t := Type[T]()
	enregistre(t)
	enregistre(reflect.PointerTo(t))
}

func init() {
	for _, v := range []any{false, 0, int8(0), int16(0), int32(0), int64(0), uint(0), uint8(0),
		uint16(0), uint32(0), uint64(0), uintptr(0), float32(0), float64(0), complex64(0),
		complex128(0), "", []int{}, []string{}, []float64{}, []byte{}, []any{},
		map[string]int{}, map[string]any{}, map[int]int{}} {
		enregistre(reflect.TypeOf(v))
	}
	// Erreurs de la bibliothèque (errors.New, fmt.Errorf avec %w, errors.Join, strconv) : des
	// pointeurs, donc des nœuds — leur IDENTITÉ voyage, et `err == ErrVide`, `errors.Is` et
	// `errors.As` se comportent chez le noteur comme dans le code soumis.
	e := errors.New("x")
	for _, v := range []error{e, fmt.Errorf("%w", e), fmt.Errorf("%w%w", e, e), errors.Join(e, e),
		&strconv.NumError{}} {
		enregistre(reflect.TypeOf(v))
	}
	// Sentinelles de la bibliothèque : le MÊME nœud des deux côtés, sous un numéro réservé
	// (chaque processus a les siennes ; `errors.Is(err, io.EOF)` doit valoir chez le noteur).
	for i, s := range []error{io.EOF, io.ErrUnexpectedEOF, io.ErrShortWrite, io.ErrClosedPipe,
		strconv.ErrRange, strconv.ErrSyntax, errors.ErrUnsupported, os.ErrNotExist, os.ErrExist,
		os.ErrPermission, os.ErrInvalid} {
		if v := reflect.ValueOf(s); v.Kind() == reflect.Pointer && !v.IsNil() {
			instantane(inscrit(2*i+1, v))
		}
	}
}

// Erreur dont le type n'est pas au fil : son message voyage.
type Erreur struct{ Msg string }

func (e *Erreur) Error() string { return e.Msg }

var typeErreur = reflect.TypeOf((*error)(nil)).Elem()

// ───────────────────────────── Nœuds persistants ─────────────────────────────

type cle struct {
	p uintptr
	t reflect.Type
	n int
}

// État d'un côté : nœud local ↔ numéro, nœuds gardés vivants, et ce que l'autre côté en sait.
type info struct {
	v reflect.Value
	// Mémoire au dernier échange (pointé ou tableau sous-jacent) ; nil : jamais échangé.
	snap []byte
	// Enfants (numéros) relevés avec la mémoire `snap` : un nœud inchangé depuis n'est pas
	// reparcouru par réflexion, ses enfants sont visités directement. nil : à relever.
	kids []int
	// Slice dont l'élément est lui-même un nœud (pointeur, slice, map) : numéro par élément
	// (-1 : nil, -2 : inconnu), pour visiter les éléments inchangés sans réflexion ; tenu par le
	// codeur ET par le décodeur (un élément reçu est connu de même).
	ekids    []int
	inconnus int // éléments à -2
	// Map : clé encodée → valeur encodée au dernier échange ; nil : à renvoyer en entier.
	entrees map[string]string
	vu      int // numéro du dernier message qui l'a visité
	// Région de mémoire du nœud (pointé, ou tableau sous-jacent entier) ; taille 0 : aucune.
	base, taille uintptr
	// Relevés une fois pour toutes (la région d'un nœud ne bouge pas) : chaque message visite
	// tous les nœuds atteints, la réflexion par visite coûtait l'essentiel du temps.
	mem     []byte // mémoire de la région (nil : map)
	carte   bool   // nœud map
	// Map dont clé et valeur n'atteignent aucun nœud : son contenu au dernier échange est
	// gardé en VALEURS (copie), comparées sans réencodage — encoder chaque entrée en hexadécimal
	// à chaque appel rendait 5 000 ajouts à une map[string]int trente fois plus lents qu'à une
	// slice. nil : à renvoyer en entier.
	simple bool
	copie  map[interface{}]interface{}
	// Map de types prédéclarés courants (map[string]int…) : copie TYPÉE et comparaison sans
	// réflexion par entrée (rapides) ; `rt` est son type sans nom.
	rapide *rapideT
	rt     reflect.Type
	copieT any
	feuille bool   // la région n'atteint aucun autre nœud
	brut    bool   // la région est sans pointeur (plage d'octets)
	// Enfants relevés par le parcours `aGen` de la réponse (enc.aretes[aDeb:aFin]) : un nœud
	// n'est traité qu'une fois par vide, ses arêtes sont contiguës (sinon, la plage ne fait
	// qu'en englober d'autres : des nœuds gardés en trop, jamais en moins).
	aGen, aDeb, aFin int
}

var (
	ids = map[cle]int{}
	// Nœuds par numéro (table dense : numéros attribués en suite, des deux côtés).
	noeuds []*info
	// Noteur : 1001, 1003… ; le serveur le passe à 1000 (1002, 1004…). En dessous : réservés.
	suite = 999
	gen   int
	// Index des régions par page de 4 Kio : un pointeur intérieur retrouve son conteneur.
	pages = map[uintptr][]int{}
)

const pageBits = 12

func noeud(id int) *info {
	if id >= 0 && id < len(noeuds) {
		return noeuds[id]
	}
	return nil
}

func nouveauNum() int {
	suite += 2
	return suite
}

func cleDe(v reflect.Value) cle {
	switch v.Kind() {
	case reflect.Slice:
		return cle{v.Pointer(), v.Type(), v.Cap()}
	case reflect.Map:
		return cle{v.Pointer(), v.Type(), -2}
	}
	return cle{v.Pointer(), v.Type(), -1}
}

// Enregistre le nœud `id` (valeur NON adressable : pointeur, slice pleine capacité ou map) et sa
// région de mémoire.
func inscrit(id int, v reflect.Value) *info {
	n := &info{v: v}
	for len(noeuds) <= id {
		noeuds = append(noeuds, nil)
	}
	noeuds[id] = n
	ids[cleDe(v)] = id
	nouveau := !typesNoeuds[v.Type()]
	typesNoeuds[v.Type()] = true
	if v.Kind() == reflect.Pointer || v.Kind() == reflect.Slice {
		if releveInterieurs(v.Type().Elem()) {
			nouveau = true
		}
	}
	if nouveau {
		clear(atteintConnu) // un nouveau type de nœud peut rendre atteignable ce qui ne l'était pas
	}
	switch v.Kind() {
	case reflect.Pointer:
		n.base, n.taille = v.Pointer(), v.Type().Elem().Size()
	case reflect.Slice:
		n.base, n.taille = v.Pointer(), uintptr(v.Cap())*v.Type().Elem().Size()
	}
	if n.carte = v.Kind() == reflect.Map; n.carte {
		// `==` confond `-0` et `+0` : une clé flottante reste au chemin encodé (comparé au bit
		// près) ; une valeur flottante aussi, sauf au différentiel typé (comparé avec le signe).
		kt, et := v.Type().Key(), v.Type().Elem()
		if kt.PkgPath() == "" && et.PkgPath() == "" && kt.Name() != "" && et.Name() != "" &&
			!flottant(kt) {
			n.rt = reflect.MapOf(kt, et)
			n.rapide = rapides[n.rt]
		}
		n.simple = n.rapide != nil || (sansNoeud(kt) && sansNoeud(et) && !flottant(kt) && !flottant(et))
	} else {
		n.mem = octets(v)
		n.feuille, n.brut = sansNoeud(v.Type().Elem()), brut(v.Type().Elem())
	}
	if n.taille > 0 {
		for p := n.base >> pageBits; p <= (n.base+n.taille-1)>>pageBits; p++ {
			pages[p] = append(pages[p], id)
		}
	}
	return n
}

// Région connue qui contient l'adresse `a` et où `ok` trouve l'objet visé.
func dedans(a uintptr, ok func(n *info, off uintptr) bool) (int, uintptr, bool) {
	for _, id := range pages[a>>pageBits] {
		n := noeud(id)
		if a >= n.base && a-n.base < n.taille && ok(n, a-n.base) {
			return id, a - n.base, true
		}
	}
	return 0, 0, false
}

// Copie NON adressable d'un pointeur, d'une map ou d'une slice : la valeur adressable désigne la
// VARIABLE (le champ), et la réécriture de ce champ au décodage changeait le nœud lui-même.
func fige(v reflect.Value) reflect.Value {
	if !v.CanAddr() {
		return v
	}
	c := reflect.New(v.Type()).Elem()
	c.Set(v)
	return reflect.ValueOf(c.Interface())
}

// Valeur lisible et inscriptible, champ non exporté compris ; copie adressable d'une valeur qui
// ne l'est pas (élément de map, valeur d'interface, résultat), pour que ses champs le soient.
func libre(v reflect.Value) reflect.Value {
	if v.CanAddr() {
		if !v.CanSet() {
			return reflect.NewAt(v.Type(), unsafe.Pointer(v.UnsafeAddr())).Elem()
		}
		return v
	}
	if v.IsValid() && v.CanInterface() {
		c := reflect.New(v.Type()).Elem()
		c.Set(v)
		return c
	}
	return v
}

// Point de départ d'une recherche dans la région de `n` : la valeur pointée, ou l'élément du
// tableau sous-jacent qui contient `off`.
func depart(n *info, off uintptr) (reflect.Value, uintptr) {
	v := n.v
	if v.Kind() == reflect.Pointer {
		return v.Elem(), off
	}
	if v.Kind() != reflect.Slice {
		return reflect.Value{}, 0
	}
	es := v.Type().Elem().Size()
	if es == 0 || off/es >= uintptr(v.Len()) {
		return reflect.Value{}, 0
	}
	i := off / es
	return v.Index(int(i)), off - i*es
}

// Descend d'un niveau vers le sous-objet (champ, élément) qui contient `off`.
func descend(v reflect.Value, off uintptr) (reflect.Value, uintptr) {
	switch v.Kind() {
	case reflect.Struct:
		for i := 0; i < v.NumField(); i++ {
			f := v.Type().Field(i)
			if s := f.Type.Size(); s > 0 && off >= f.Offset && off-f.Offset < s {
				return v.Field(i), off - f.Offset
			}
		}
	case reflect.Array:
		es := v.Type().Elem().Size()
		if es > 0 && off/es < uintptr(v.Len()) {
			i := off / es
			return v.Index(int(i)), off - i*es
		}
	}
	return reflect.Value{}, 0
}

// Objet de type `t` à `off` octets dans la région de `n` (adressable, inscriptible), ou invalide.
// Les deux côtés déclarent les mêmes types, donc les mêmes dispositions : ce parcours typé est
// le même chez l'un et chez l'autre, et le décodeur n'écrit jamais qu'à travers un type vérifié.
func cible(n *info, off uintptr, t reflect.Type) reflect.Value {
	v, o := depart(n, off)
	for prof := 0; v.IsValid() && prof < 100; prof++ {
		if o == 0 && v.Type() == t {
			return libre(v)
		}
		v, o = descend(v, o)
	}
	return reflect.Value{}
}

// Slice de type `st` (longueur l, capacité c) qui commence à `off` octets dans la région de `n`,
// ou invalide : il faut un tableau d'éléments du même type, assez long.
func tranche(n *info, off uintptr, st reflect.Type, l, c int) reflect.Value {
	e := st.Elem()
	es := e.Size()
	if es == 0 || l < 0 || l > c {
		return reflect.Value{}
	}
	if v := n.v; v.Kind() == reflect.Slice && v.Type().Elem() == e {
		if off%es != 0 || int(off/es)+c > v.Len() {
			return reflect.Value{}
		}
		i := int(off / es)
		return conv(v.Slice3(i, i+l, i+c), st)
	}
	v, o := depart(n, off)
	for prof := 0; v.IsValid() && prof < 100; prof++ {
		if v.Kind() == reflect.Array && v.Type().Elem() == e && o%es == 0 {
			i := int(o / es)
			if i+c > v.Len() {
				return reflect.Value{}
			}
			return conv(libre(v).Slice3(i, i+l, i+c), st)
		}
		v, o = descend(v, o)
	}
	return reflect.Value{}
}

func conv(r reflect.Value, t reflect.Type) reflect.Value {
	if r.Type() == t {
		return r
	}
	if r.Type().ConvertibleTo(t) {
		return r.Convert(t)
	}
	return reflect.Value{}
}

// Type SANS pointeur (scalaires, tableaux et structures de scalaires) : sa mémoire se copie
// octet par octet, sans risque pour le ramasse-miettes.
var brutConnu = map[reflect.Type]bool{}

func brut(t reflect.Type) bool {
	if b, ok := brutConnu[t]; ok {
		return b
	}
	r := false
	switch t.Kind() {
	case reflect.Bool, reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
		reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64, reflect.Uintptr,
		reflect.Float32, reflect.Float64, reflect.Complex64, reflect.Complex128:
		r = true
	case reflect.Array:
		r = brut(t.Elem())
	case reflect.Struct:
		r = true
		for i := 0; i < t.NumField(); i++ {
			if !brut(t.Field(i).Type) {
				r = false
				break
			}
		}
	}
	brutConnu[t] = r
	return r
}

// Type qui contient un flottant ou un complexe (structures et tableaux compris).
func flottant(t reflect.Type) bool {
	switch t.Kind() {
	case reflect.Float32, reflect.Float64, reflect.Complex64, reflect.Complex128:
		return true
	case reflect.Array:
		return flottant(t.Elem())
	case reflect.Struct:
		for i := 0; i < t.NumField(); i++ {
			if flottant(t.Field(i).Type) {
				return true
			}
		}
	}
	return false
}

// Égalité au SIGNE près pour un flottant (`-0` et `+0` diffèrent, comme sur le fil).
func meme[V comparable](a, b V) bool {
	if a != b {
		return false
	}
	switch x := any(a).(type) {
	case float64:
		return math.Signbit(x) == math.Signbit(any(b).(float64))
	case float32:
		return math.Signbit(float64(x)) == math.Signbit(float64(any(b).(float32)))
	}
	return true
}

// Type qui n'atteint aucun nœud (scalaires et chaînes, en tableaux et structures) : un élément
// inchangé n'a rien à faire visiter.
var sansNoeudConnu = map[reflect.Type]bool{}

func sansNoeud(t reflect.Type) bool {
	if b, ok := sansNoeudConnu[t]; ok {
		return b
	}
	r := brut(t)
	switch t.Kind() {
	case reflect.String:
		r = true
	case reflect.Array:
		r = sansNoeud(t.Elem())
	case reflect.Struct:
		r = true
		for i := 0; i < t.NumField(); i++ {
			if !sansNoeud(t.Field(i).Type) {
				r = false
				break
			}
		}
	}
	sansNoeudConnu[t] = r
	return r
}

// Élément qui EST un nœud (ou nil) : sa visite ne demande que son numéro.
func unNoeud(t reflect.Type) bool {
	k := t.Kind()
	return k == reflect.Pointer || k == reflect.Slice || k == reflect.Map
}

// Mémoire d'un nœud (pointé ou tableau sous-jacent) ; nil pour une map.
func octets(v reflect.Value) []byte {
	switch v.Kind() {
	case reflect.Pointer:
		n := int(v.Type().Elem().Size())
		if n == 0 {
			return []byte{}
		}
		return unsafe.Slice((*byte)(v.UnsafePointer()), n)
	case reflect.Slice:
		n := v.Cap() * int(v.Type().Elem().Size())
		if n == 0 {
			return []byte{}
		}
		return unsafe.Slice((*byte)(v.UnsafePointer()), n)
	}
	return nil
}

// Numéros par élément d'une slice de nœuds, (ré)initialisés à « inconnu » si la capacité change.
func (n *info) elements(c int) {
	if len(n.ekids) != c {
		n.ekids = make([]int, c)
		for i := range n.ekids {
			n.ekids[i] = -2
		}
		n.inconnus = c
	}
}

func (n *info) pose(i, k int) {
	if n.ekids[i] == -2 {
		n.inconnus--
	}
	n.ekids[i] = k
}

func instantane(n *info) {
	if !n.carte {
		n.snap = append(n.snap[:0], n.mem...)
	}
}

// ───────────────────────────── Codage ─────────────────────────────

const profMax = 200000

type enc struct {
	out  []byte
	muet int // parcours sans écriture (nœud inchangé : ses enfants sont visités)
	err  string
	prof int
	gen  int
	file []int
	// Enfants du nœud en cours de contenu (relevé de info.kids), nil hors relevé.
	kids *[]int
	// Relevé seulement (serveur, avant l'appel) : tous les nœuds parcourus, aucun écrit, aucun
	// instantané touché.
	releve bool
	// Nœuds GARDÉS par le code soumis (réponse du serveur) : arêtes parent → enfant relevées
	// pendant vide (`pere` : nœud en cours), racines visitées par lesAutres. Leur fermeture est
	// la liste renvoyée au noteur — sans troisième parcours, et sans l'état du harnais.
	// Enfants à plat (plage par parent, info.aDeb/aFin), relevés seulement s'il y a des
	// racines : sans état gardé, rien n'est relevé ; avec, aucune table par appel.
	aretes    []int
	suivi     bool
	pere      int
	racines   []int
	enRacines bool
}

func nouvelEnc() *enc {
	gen++
	return &enc{gen: gen}
}

func (e *enc) ecris(s string) {
	if e.muet == 0 {
		e.out = append(e.out, s...)
	}
}

func (e *enc) echec(msg string) {
	if e.err == "" {
		e.err = msg
	}
}

// Lien vers le nœud `id` : enfant du nœud en cours, visité une fois par message.
func (e *enc) lien(id int) {
	if e.kids != nil {
		*e.kids = append(*e.kids, id)
	}
	e.visite(id)
}

func (e *enc) nouveau(v reflect.Value) int {
	id := nouveauNum()
	inscrit(id, fige(v))
	e.lien(id)
	return id
}

func (e *enc) visite(id int) {
	if e.suivi {
		if e.enRacines {
			e.racines = append(e.racines, id)
		} else if e.pere > 0 && len(e.racines) > 0 {
			if p := noeud(e.pere); p != nil {
				if p.aGen != e.gen {
					p.aGen, p.aDeb = e.gen, len(e.aretes)
				}
				e.aretes = append(e.aretes, id)
				p.aFin = len(e.aretes)
			}
		}
	}
	if n := noeud(id); n != nil && n.vu != e.gen {
		n.vu = e.gen
		e.file = append(e.file, id)
	}
}

func itoa(n int) string { return strconv.Itoa(n) }

func (e *enc) valeur(v reflect.Value) {
	if e.err != "" {
		return
	}
	e.prof++
	defer func() { e.prof-- }()
	if e.prof > profMax {
		e.echec("valeur trop profonde")
		return
	}
	v = libre(v)
	switch v.Kind() {
	case reflect.Bool:
		if v.Bool() {
			e.ecris("b1;")
		} else {
			e.ecris("b0;")
		}
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		if e.muet == 0 {
			e.ecris("i" + strconv.FormatInt(v.Int(), 10) + ";")
		}
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64, reflect.Uintptr:
		if e.muet == 0 {
			e.ecris("u" + strconv.FormatUint(v.Uint(), 10) + ";")
		}
	case reflect.Float32, reflect.Float64:
		if e.muet == 0 {
			e.ecris("f" + strconv.FormatUint(math.Float64bits(v.Float()), 16) + ";")
		}
	case reflect.Complex64, reflect.Complex128:
		if e.muet == 0 {
			c := v.Complex()
			e.ecris("c" + strconv.FormatUint(math.Float64bits(real(c)), 16) + "," +
				strconv.FormatUint(math.Float64bits(imag(c)), 16) + ";")
		}
	case reflect.String:
		if e.muet == 0 {
			e.ecris("s" + hex.EncodeToString([]byte(v.String())) + ";")
		}
	case reflect.Struct:
		if e.muet > 0 && sansNoeud(v.Type()) {
			return
		}
		e.ecris("{")
		for i := 0; i < v.NumField(); i++ {
			e.valeur(v.Field(i))
		}
		e.ecris("}")
	case reflect.Array:
		if e.muet > 0 && sansNoeud(v.Type()) {
			return
		}
		e.ecris("[")
		for i := 0; i < v.Len(); i++ {
			e.valeur(v.Index(i))
		}
		e.ecris("]")
	case reflect.Pointer:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		if id, ok := ids[cleDe(v)]; ok {
			e.lien(id)
			e.ecris("p" + itoa(id) + ";")
			return
		}
		if t := v.Type().Elem(); t.Size() > 0 {
			if id, off, ok := dedans(v.Pointer(), func(n *info, o uintptr) bool {
				return cible(n, o, t).IsValid()
			}); ok {
				e.lien(id)
				e.ecris("q" + itoa(id) + "," + strconv.FormatUint(uint64(off), 10) + ";")
				return
			}
		}
		e.ecris("p" + itoa(e.nouveau(v)) + ";")
	case reflect.Slice:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		l, c := v.Len(), v.Cap()
		suf := "," + itoa(l) + "," + itoa(c) + ";"
		plein := v.Slice3(0, c, c)
		if id, ok := ids[cleDe(plein)]; ok {
			e.lien(id)
			e.ecris("l" + itoa(id) + suf)
			return
		}
		if st := v.Type(); st.Elem().Size() > 0 && c > 0 {
			if id, off, ok := dedans(v.Pointer(), func(n *info, o uintptr) bool {
				return tranche(n, o, st, l, c).IsValid()
			}); ok {
				e.lien(id)
				e.ecris("k" + itoa(id) + "," + strconv.FormatUint(uint64(off), 10) + suf)
				return
			}
		}
		e.ecris("l" + itoa(e.nouveau(plein)) + suf)
	case reflect.Map:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		if id, ok := ids[cleDe(v)]; ok {
			e.lien(id)
			e.ecris("m" + itoa(id) + ";")
			return
		}
		e.ecris("m" + itoa(e.nouveau(v)) + ";")
	case reflect.Interface:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		d := v.Elem()
		if t, ok := registre[d.Type().String()]; ok && t == d.Type() {
			e.ecris("t" + hex.EncodeToString([]byte(d.Type().String())) + ":")
			e.valeur(d)
			return
		}
		if d.Type().Implements(typeErreur) {
			if er, ok := d.Interface().(error); ok {
				e.ecris("e" + hex.EncodeToString([]byte(er.Error())) + ";")
				return
			}
		}
		e.echec("type non transportable : " + d.Type().String())
	case reflect.Func, reflect.Chan, reflect.UnsafePointer:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		e.echec("type non transportable : " + v.Type().String())
	default:
		e.echec("type non transportable : " + v.Type().String())
	}
}

// Contenu d'un nœud (pointé ou tableau sous-jacent ; une map passe par carte). `avant` :
// instantané au dernier échange (nil s'il est nouveau pour l'autre côté). Type sans pointeur :
// seule la plage d'octets modifiée part ; slice d'un autre type : seuls ses éléments modifiés.
func (e *enc) contenu(n *info, avant []byte) {
	v := n.v
	if n.brut {
		e.plage(n.mem, avant)
		return
	}
	switch v.Kind() {
	case reflect.Pointer:
		e.valeur(v.Elem())
	case reflect.Slice:
		et := v.Type().Elem()
		c, es := v.Cap(), int(et.Size())
		seul := unNoeud(et)
		if seul {
			n.elements(c)
		}
		var change []int
		delta := e.muet == 0 && es > 0 && avant != nil && len(avant) == c*es
		if delta {
			cur := n.mem
			for i := 0; i < c && delta; i++ {
				if !bytes.Equal(cur[i*es:(i+1)*es], avant[i*es:(i+1)*es]) {
					change = append(change, i)
					delta = 2*len(change) <= c
				}
			}
		}
		if !delta {
			e.ecris("c" + itoa(c) + ":")
			for i := 0; i < c; i++ {
				e.element(n, v, i, seul)
			}
			return
		}
		e.ecris("C" + itoa(len(change)) + ":")
		for _, i := range change {
			e.ecris("i" + itoa(i) + ";")
			e.element(n, v, i, seul)
		}
		if n.feuille {
			return
		}
		// Éléments inchangés : leurs nœuds peuvent avoir changé, ils sont visités.
		j := 0
		for i := 0; i < c; i++ {
			if j < len(change) && change[j] == i {
				j++
				continue
			}
			if seul && n.ekids[i] != -2 {
				if k := n.ekids[i]; k >= 0 {
					e.lien(k)
				}
				continue
			}
			e.muet++
			e.element(n, v, i, seul)
			e.muet--
		}
	}
}

func (e *enc) element(n *info, v reflect.Value, i int, seul bool) {
	if !seul || e.kids == nil {
		e.valeur(v.Index(i))
		return
	}
	l := len(*e.kids)
	e.valeur(v.Index(i))
	if len(*e.kids) > l {
		n.pose(i, (*e.kids)[len(*e.kids)-1])
	} else {
		n.pose(i, -1)
	}
}

// Map : chaque entrée est encodée (ses nœuds visités), puis comparée à ce que l'autre côté en
// sait ; seules les clés posées ou retirées partent. La map n'est jamais vidée chez l'autre : un
// parcours du harnais en cours ne perd pas ses entrées.
func (e *enc) carte(id int, n *info) {
	if n.simple {
		e.carteSimple(id, n)
		return
	}
	v := n.v
	kids := []int{}
	e.kids = &kids
	muet := e.muet
	e.muet = 0
	cur := make(map[string]string, v.Len())
	var cles, vals []string
	dup := false
	it := v.MapRange()
	for it.Next() && e.err == "" {
		s := len(e.out)
		e.valeur(it.Key())
		ks := string(e.out[s:])
		e.out = e.out[:s]
		e.valeur(it.Value())
		vs := string(e.out[s:])
		e.out = e.out[:s]
		if _, ok := cur[ks]; ok {
			dup = true // clés NaN : pas de différentiel possible
		}
		cur[ks] = vs
		cles, vals = append(cles, ks), append(vals, vs)
	}
	e.muet = muet
	e.kids = nil
	if e.releve || e.err != "" || (n.entrees != nil && !dup && egales(n.entrees, cur)) {
		return
	}
	e.ecris("x" + itoa(id) + ":")
	if n.entrees == nil || dup {
		e.ecris("e" + itoa(len(cles)) + ":")
		for i := range cles {
			e.ecris(cles[i])
			e.ecris(vals[i])
		}
	} else {
		var poses []int
		var retirees []string
		for i, ks := range cles {
			if old, ok := n.entrees[ks]; !ok || old != vals[i] {
				poses = append(poses, i)
			}
		}
		for ks := range n.entrees {
			if _, ok := cur[ks]; !ok {
				retirees = append(retirees, ks)
			}
		}
		e.ecris("d" + itoa(len(poses)) + "," + itoa(len(retirees)) + ":")
		for _, i := range poses {
			e.ecris(cles[i])
			e.ecris(vals[i])
		}
		for _, ks := range retirees {
			e.ecris(ks)
		}
	}
	if dup {
		n.entrees = nil
	} else {
		n.entrees = cur
	}
}

// Map sans nœud : rien à visiter (le relevé s'arrête là), et le différentiel se calcule sur les
// valeurs. Une clé qui n'est pas égale à elle-même (NaN) rend le différentiel impossible : la
// map repart en entier.
func (e *enc) carteSimple(id int, n *info) {
	if e.releve || e.err != "" {
		return
	}
	if n.rapide != nil {
		e.carteRapide(id, n)
		return
	}
	v := n.v
	var poses []reflect.Value
	vues, dup := 0, false
	it := v.MapRange()
	for it.Next() {
		k := it.Key().Interface()
		if k != k {
			dup = true
			break
		}
		if n.copie == nil {
			continue
		}
		old, ok := n.copie[k]
		if ok {
			vues++
		}
		if !ok || old != it.Value().Interface() {
			poses = append(poses, it.Key())
		}
	}
	if n.copie != nil && !dup && len(poses) == 0 && vues == len(n.copie) {
		return
	}
	muet := e.muet
	e.muet = 0
	defer func() { e.muet = muet }()
	e.ecris("x" + itoa(id) + ":")
	if n.copie == nil || dup {
		e.ecris("e" + itoa(v.Len()) + ":")
		it := v.MapRange()
		for it.Next() {
			e.valeur(it.Key())
			e.valeur(it.Value())
		}
		n.copie = nil
		if !dup {
			n.copie = copieDe(v)
		}
		return
	}
	var retirees []interface{}
	if vues < len(n.copie) {
		for k := range n.copie {
			if !v.MapIndex(reflect.ValueOf(k)).IsValid() {
				retirees = append(retirees, k)
			}
		}
	}
	e.ecris("d" + itoa(len(poses)) + "," + itoa(len(retirees)) + ":")
	for _, k := range poses {
		val := v.MapIndex(k)
		e.valeur(k)
		e.valeur(val)
		n.copie[k.Interface()] = val.Interface()
	}
	kt := v.Type().Key()
	for _, k := range retirees {
		e.valeur(reflect.ValueOf(k).Convert(kt))
		delete(n.copie, k)
	}
}

// Opérations TYPÉES d'une map de types prédéclarés : différentiel et copie sans réflexion par
// entrée (une map[string]int de 10 000 entrées visitée à chaque appel coûtait l'essentiel du temps).
type rapideT struct {
	diff  func(cur, old any) (poses, retirees []any, nan bool)
	clone func(cur any) any
}

var rapides = map[reflect.Type]*rapideT{}

func rapideDe[K comparable, V comparable]() {
	// Valeur flottante : égalité au signe près (`meme`), décidée UNE fois pour le type.
	var zero V
	_, f64 := any(zero).(float64)
	_, f32 := any(zero).(float32)
	egal := func(a, b V) bool { return a == b }
	if f64 || f32 {
		egal = meme[V]
	}
	rapides[reflect.TypeOf(map[K]V(nil))] = &rapideT{
		diff: func(c, o any) (p, r []any, nan bool) {
			cm := c.(map[K]V)
			om, _ := o.(map[K]V)
			vues := 0
			for k, v := range cm {
				if k != k {
					return nil, nil, true
				}
				ov, ok := om[k]
				if ok {
					vues++
				}
				if !ok || !egal(ov, v) {
					p = append(p, k)
				}
			}
			if vues < len(om) {
				for k := range om {
					if _, ok := cm[k]; !ok {
						r = append(r, k)
					}
				}
			}
			return p, r, false
		},
		clone: func(c any) any { return maps.Clone(c.(map[K]V)) },
	}
}

func rapidesDe[K comparable]() {
	rapideDe[K, int]()
	rapideDe[K, int64]()
	rapideDe[K, int32]()
	rapideDe[K, uint8]()
	rapideDe[K, float64]()
	rapideDe[K, string]()
	rapideDe[K, bool]()
}

func init() {
	rapidesDe[string]()
	rapidesDe[int]()
	rapidesDe[int64]()
	rapidesDe[int32]()
	rapidesDe[uint8]()
	rapidesDe[float64]()
	rapidesDe[bool]()
}

func (e *enc) carteRapide(id int, n *info) {
	v := n.v
	cur := v.Convert(n.rt).Interface()
	if n.copieT == nil {
		e.carteEntiere(id, n)
		return
	}
	poses, retirees, nan := n.rapide.diff(cur, n.copieT)
	if nan {
		e.carteEntiere(id, n)
		return
	}
	if len(poses) == 0 && len(retirees) == 0 {
		return
	}
	muet := e.muet
	e.muet = 0
	defer func() { e.muet = muet }()
	kt := v.Type().Key()
	old := reflect.ValueOf(n.copieT)
	cv := reflect.ValueOf(cur)
	e.ecris("x" + itoa(id) + ":d" + itoa(len(poses)) + "," + itoa(len(retirees)) + ":")
	for _, k := range poses {
		kv := reflect.ValueOf(k)
		e.valeur(kv.Convert(kt))
		e.valeur(v.MapIndex(kv.Convert(kt)))
		old.SetMapIndex(kv, cv.MapIndex(kv)) // copie tenue à jour entrée par entrée
	}
	for _, k := range retirees {
		kv := reflect.ValueOf(k)
		e.valeur(kv.Convert(kt))
		old.SetMapIndex(kv, reflect.Value{})
	}
}

// Map rapide envoyée EN ENTIER (premier échange, clé NaN) ; copie typée gardée sauf clé NaN.
func (e *enc) carteEntiere(id int, n *info) {
	v := n.v
	muet := e.muet
	e.muet = 0
	defer func() { e.muet = muet }()
	e.ecris("x" + itoa(id) + ":e" + itoa(v.Len()) + ":")
	nan := false
	it := v.MapRange()
	for it.Next() {
		if k := it.Key(); !k.Equal(k) {
			nan = true
		}
		e.valeur(it.Key())
		e.valeur(it.Value())
	}
	n.copieT = nil
	if !nan {
		n.copieT = n.rapide.clone(v.Convert(n.rt).Interface())
	}
}

// Copie typée après réception (même état des deux côtés) ; nil sur une clé NaN.
func recopieRapide(n *info) {
	cur := n.v.Convert(n.rt).Interface()
	if _, _, nan := n.rapide.diff(cur, nil); nan {
		n.copieT = nil
		return
	}
	n.copieT = n.rapide.clone(cur)
}

func copieDe(v reflect.Value) map[interface{}]interface{} {
	c := make(map[interface{}]interface{}, v.Len())
	it := v.MapRange()
	for it.Next() {
		k := it.Key().Interface()
		if k != k {
			return nil
		}
		c[k] = it.Value().Interface()
	}
	return c
}

func egales(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if w, ok := b[k]; !ok || w != v {
			return false
		}
	}
	return true
}

func (e *enc) plage(cur, avant []byte) {
	lo, hi := 0, len(cur)
	if avant != nil && len(avant) == len(cur) {
		for lo < hi && cur[lo] == avant[lo] {
			lo++
		}
		for hi > lo && cur[hi-1] == avant[hi-1] {
			hi--
		}
	}
	e.ecris("R" + itoa(lo) + "," + itoa(hi) + ":" + hex.EncodeToString(cur[lo:hi]) + ";")
}

// File des nœuds visités : les nœuds modifiés depuis le dernier échange partent (`x<n>:…`), les
// autres sont seulement parcourus (leurs enfants peuvent avoir changé). Ordre de découverte : un
// nœud nouveau pour l'autre côté y est toujours nommé avant son contenu, et une région avant
// tout pointeur intérieur qui la vise.
func (e *enc) vide() {
	defer func() { e.pere = 0 }()
	for i := 0; i < len(e.file) && e.err == ""; i++ {
		id := e.file[i]
		e.pere = id
		n := noeuds[id]
		if n.carte {
			e.carte(id, n)
			continue
		}
		inchange := n.snap != nil && bytes.Equal(n.snap, n.mem)
		if !e.releve && !inchange {
			e.ecris("x" + itoa(id) + ":")
			kids := []int{}
			e.kids = &kids
			e.contenu(n, n.snap)
			e.kids = nil
			instantane(n)
			n.kids = kids
			continue
		}
		if n.feuille {
			continue
		}
		if inchange && n.kids != nil {
			for _, k := range n.kids {
				e.visite(k)
			}
			continue
		}
		if inchange && n.ekids != nil && n.inconnus == 0 {
			for _, k := range n.ekids {
				if k >= 0 {
					e.visite(k)
				}
			}
			continue
		}
		kids := []int{}
		e.kids = &kids
		e.muet++
		e.contenu(n, nil)
		e.muet--
		e.kids = nil
		if inchange {
			n.kids = kids
		}
	}
}

func (e *enc) texte() string { return string(e.out) }

// ───────────────────────────── Décodage ─────────────────────────────

type dec struct {
	s       string
	i       int
	err     string
	prof    int
	touches []int
}

func (d *dec) echec(msg string) {
	if d.err == "" {
		d.err = msg
	}
}

func (d *dec) jeton() (byte, string) {
	if d.i >= len(d.s) {
		d.echec("fin du message")
		return 0, ""
	}
	c := d.s[d.i]
	d.i++
	if c == '{' || c == '}' || c == '[' || c == ']' {
		return c, ""
	}
	j := strings.IndexAny(d.s[d.i:], ";:")
	if j < 0 {
		d.echec("message tronqué")
		return 0, ""
	}
	corps := d.s[d.i : d.i+j]
	d.i += j + 1
	return c, corps
}

func (d *dec) entier(s string) int {
	n, err := strconv.Atoi(s)
	if err != nil || n < 0 || n > len(d.s)+1<<30 {
		d.echec("entier invalide")
		return 0
	}
	return n
}

// Entiers séparés par des virgules, exactement `n`.
func (d *dec) entiers(s string, n int) []int {
	parts := strings.Split(s, ",")
	if len(parts) != n {
		d.echec("liste d'entiers")
		return make([]int, n)
	}
	out := make([]int, n)
	for i, p := range parts {
		out[i] = d.entier(p)
	}
	return out
}

// Nœud CONNU `id`.
func (d *dec) connu(id int) *info {
	n := noeud(id)
	if n == nil {
		d.echec("nœud inconnu")
		return nil
	}
	d.touches = append(d.touches, id)
	return n
}

// Nœud `id` du type `t` : le connu, ou un nouveau, enregistré sous ce numéro. Un nœud nouveau
// porte un numéro de l'AUTRE côté (parité, hors des numéros réservés) : sinon il prendrait la
// place d'un nœud que ce côté créera.
func (d *dec) noeud(id int, t reflect.Type, cree func() reflect.Value) (reflect.Value, bool) {
	if n := noeud(id); n != nil {
		if n.v.Type() != t {
			d.echec("nœud de type inattendu")
			return n.v, false
		}
		d.touches = append(d.touches, id)
		return n.v, true
	}
	// Numéros attribués en suite : un saut plus grand que le message ne vient pas d'un vrai
	// nœud (borne la table).
	if id <= 1000 || id%2 == suite%2 || id > max(len(noeuds), 1002)+2*len(d.s)+2 {
		d.echec("numéro de nœud invalide")
		return reflect.Value{}, false
	}
	v := cree()
	inscrit(id, v)
	d.touches = append(d.touches, id)
	return v, true
}

func (d *dec) valeur(v reflect.Value) {
	if d.err != "" {
		return
	}
	d.prof++
	defer func() { d.prof-- }()
	if d.prof > profMax {
		d.echec("valeur trop profonde")
		return
	}
	v = libre(v)
	c, corps := d.jeton()
	if d.err != "" {
		return
	}
	k := v.Kind()
	switch {
	case c == 'n' && (k == reflect.Pointer || k == reflect.Slice || k == reflect.Map ||
		k == reflect.Interface || k == reflect.Func || k == reflect.Chan || k == reflect.UnsafePointer):
		v.Set(reflect.Zero(v.Type()))
	case c == 'b' && k == reflect.Bool:
		v.SetBool(corps == "1")
	case c == 'i' && v.CanInt():
		n, err := strconv.ParseInt(corps, 10, 64)
		if err != nil {
			d.echec("entier")
		}
		v.SetInt(n)
	case c == 'u' && v.CanUint():
		n, err := strconv.ParseUint(corps, 10, 64)
		if err != nil {
			d.echec("entier")
		}
		v.SetUint(n)
	case c == 'f' && v.CanFloat():
		n, err := strconv.ParseUint(corps, 16, 64)
		if err != nil {
			d.echec("flottant")
		}
		v.SetFloat(math.Float64frombits(n))
	case c == 'c' && v.CanComplex():
		parts := strings.SplitN(corps, ",", 2)
		if len(parts) != 2 {
			d.echec("complexe")
			return
		}
		re, e1 := strconv.ParseUint(parts[0], 16, 64)
		im, e2 := strconv.ParseUint(parts[1], 16, 64)
		if e1 != nil || e2 != nil {
			d.echec("complexe")
		}
		v.SetComplex(complex(math.Float64frombits(re), math.Float64frombits(im)))
	case c == 's' && k == reflect.String:
		b, err := hex.DecodeString(corps)
		if err != nil {
			d.echec("chaîne")
		}
		v.SetString(string(b))
	case c == '{' && k == reflect.Struct:
		for i := 0; i < v.NumField() && d.err == ""; i++ {
			d.valeur(v.Field(i))
		}
		if c2, _ := d.jeton(); c2 != '}' {
			d.echec("structure")
		}
	case c == '[' && k == reflect.Array:
		for i := 0; i < v.Len() && d.err == ""; i++ {
			d.valeur(v.Index(i))
		}
		if c2, _ := d.jeton(); c2 != ']' {
			d.echec("tableau")
		}
	case c == 'p' && k == reflect.Pointer:
		t := v.Type()
		n, ok := d.noeud(d.entier(corps), t, func() reflect.Value { return reflect.New(t.Elem()) })
		if ok && d.err == "" {
			v.Set(n)
		}
	case c == 'q' && k == reflect.Pointer:
		// Pointeur INTÉRIEUR : l'objet du type pointé, à ce décalage dans une région connue.
		x := d.entiers(corps, 2)
		n := d.connu(x[0])
		if d.err != "" {
			return
		}
		t := v.Type()
		o := cible(n, uintptr(x[1]), t.Elem())
		var p reflect.Value
		if o.IsValid() {
			p = conv(reflect.NewAt(t.Elem(), unsafe.Pointer(o.UnsafeAddr())), t)
		}
		if !p.IsValid() {
			d.echec("pointeur intérieur invalide")
			return
		}
		v.Set(p)
	case c == 'l' && k == reflect.Slice:
		x := d.entiers(corps, 3)
		id, l, capa := x[0], x[1], x[2]
		if d.err != "" || l > capa || capa > 1<<31 {
			d.echec("slice")
			return
		}
		t := v.Type()
		// Tableau NOUVEAU : son contenu entier suit dans ce message — une capacité plus grande
		// que le message ne vient pas d'un vrai tableau (borne la mémoire allouée ici).
		if noeud(id) == nil && t.Elem().Size() > 0 && capa > len(d.s) {
			d.echec("slice démesurée")
			return
		}
		n, ok := d.noeud(id, t, func() reflect.Value { return reflect.MakeSlice(t, capa, capa) })
		if !ok || d.err != "" || n.Cap() != capa {
			d.echec("slice")
			return
		}
		v.Set(n.Slice(0, l))
	case c == 'k' && k == reflect.Slice:
		// Slice INTÉRIEURE (`q[1:]`, `t[:2:2]`, tableau d'un champ) d'une région connue.
		x := d.entiers(corps, 4)
		n := d.connu(x[0])
		if d.err != "" {
			return
		}
		s := tranche(n, uintptr(x[1]), v.Type(), x[2], x[3])
		if !s.IsValid() {
			d.echec("slice intérieure invalide")
			return
		}
		v.Set(s)
	case c == 'm' && k == reflect.Map:
		t := v.Type()
		n, ok := d.noeud(d.entier(corps), t, func() reflect.Value { return reflect.MakeMap(t) })
		if ok && d.err == "" {
			v.Set(n)
		}
	case c == 't' && k == reflect.Interface:
		nom, err := hex.DecodeString(corps)
		t, ok := registre[string(nom)]
		if err != nil || !ok || !t.Implements(v.Type()) {
			d.echec("type dynamique inconnu : " + string(nom))
			return
		}
		x := reflect.New(t).Elem()
		d.valeur(x)
		if d.err == "" {
			v.Set(x)
		}
	case c == 'e' && k == reflect.Interface:
		b, err := hex.DecodeString(corps)
		var er error = &Erreur{string(b)}
		if err != nil || !reflect.TypeOf(er).Implements(v.Type()) {
			d.echec("erreur")
			return
		}
		v.Set(reflect.ValueOf(er))
	default:
		d.echec("jeton « " + string(c) + " » inattendu pour " + v.Type().String())
	}
}

func (d *dec) plage(mem []byte) {
	c, corps := d.jeton()
	if c != 'R' {
		d.echec("plage attendue")
		return
	}
	x := d.entiers(corps, 2)
	lo, hi := x[0], x[1]
	j := strings.IndexByte(d.s[d.i:], ';')
	if d.err != "" || j < 0 || lo > hi || hi > len(mem) || 2*(hi-lo) != j {
		d.echec("plage invalide")
		return
	}
	if _, err := hex.Decode(mem[lo:hi], []byte(d.s[d.i:d.i+j])); err != nil {
		d.echec("plage")
	}
	d.i += j + 1
}

func (d *dec) contenu(n *info) {
	v := n.v
	if n.brut {
		d.plage(n.mem)
		return
	}
	switch v.Kind() {
	case reflect.Pointer:
		d.valeur(v.Elem())
	case reflect.Slice:
		seul := unNoeud(v.Type().Elem())
		if seul {
			n.elements(v.Cap())
		}
		c, corps := d.jeton()
		switch c {
		case 'c':
			if d.entier(corps) != v.Cap() {
				d.echec("contenu de slice")
				return
			}
			for i := 0; i < v.Cap() && d.err == ""; i++ {
				d.element(n, v, i, seul)
			}
		case 'C':
			k := d.entier(corps)
			if k > v.Cap() {
				d.echec("contenu de slice")
				return
			}
			for j := 0; j < k && d.err == ""; j++ {
				c2, corps2 := d.jeton()
				i := d.entier(corps2)
				if c2 != 'i' || d.err != "" || i >= v.Cap() {
					d.echec("élément de slice")
					return
				}
				d.element(n, v, i, seul)
			}
		default:
			d.echec("contenu de slice")
		}
	case reflect.Map:
		d.carte(n)
	}
}

// Élément reçu ; d'une slice de nœuds, son numéro est noté (le nœud que son jeton a nommé).
func (d *dec) element(n *info, v reflect.Value, i int, seul bool) {
	l := len(d.touches)
	d.valeur(v.Index(i))
	if seul && d.err == "" {
		if len(d.touches) > l {
			n.pose(i, d.touches[len(d.touches)-1])
		} else {
			n.pose(i, -1)
		}
	}
}

// Clé ou valeur décodée dans une valeur neuve, avec son texte (instantané de la map).
func (d *dec) lu(t reflect.Type) (reflect.Value, string) {
	x := reflect.New(t).Elem()
	s := d.i
	d.valeur(x)
	if d.err != "" {
		return x, ""
	}
	return x, d.s[s:d.i]
}

// Clé relue depuis son texte d'instantané (retrait d'une clé disparue).
func relue(ks string, t reflect.Type) (reflect.Value, bool) {
	sd := &dec{s: ks}
	x := reflect.New(t).Elem()
	sd.valeur(x)
	return x, sd.err == "" && sd.i == len(ks)
}

func (d *dec) carte(n *info) {
	v := n.v
	kt, et := v.Type().Key(), v.Type().Elem()
	c, corps := d.jeton()
	switch c {
	case 'e':
		l := d.entier(corps)
		if d.err != "" || l > len(d.s) {
			d.echec("contenu de map")
			return
		}
		neuf := make(map[string]string, l)
		type paire struct {
			k, e   reflect.Value
			ks, vs string
		}
		ps := make([]paire, 0, l)
		dup := false
		for i := 0; i < l && d.err == ""; i++ {
			kv, ks := d.lu(kt)
			ev, vs := d.lu(et)
			if _, ok := neuf[ks]; ok {
				dup = true
			}
			neuf[ks] = vs
			ps = append(ps, paire{kv, ev, ks, vs})
		}
		if d.err != "" {
			return
		}
		// Clés disparues retirées une à une : la map n'est pas vidée (un parcours du harnais en
		// cours sauterait des entrées).
		if n.rapide != nil && n.copieT != nil && !dup {
			// Même logique, sur la copie typée.
			old := reflect.ValueOf(n.copieT)
			kept := make(map[interface{}]bool, len(ps))
			for _, p := range ps {
				kept[p.k.Interface()] = true
			}
			it := old.MapRange()
			for it.Next() {
				if !kept[it.Key().Interface()] {
					v.SetMapIndex(it.Key().Convert(kt), reflect.Value{})
				}
			}
			// Toutes posées : une valeur `-0` égale à `+0` pour Equal doit quand même changer.
			for _, p := range ps {
				v.SetMapIndex(p.k, p.e)
			}
			recopieRapide(n)
			return
		}
		if n.rapide != nil {
			if v.Len() > 0 {
				v.Clear()
			}
			for _, p := range ps {
				v.SetMapIndex(p.k, p.e)
			}
			recopieRapide(n)
			return
		}
		if n.simple && n.copie != nil && !dup {
			kept := make(map[interface{}]bool, len(ps))
			for _, p := range ps {
				kept[p.k.Interface()] = true
			}
			for k := range n.copie {
				if !kept[k] {
					v.SetMapIndex(reflect.ValueOf(k).Convert(kt), reflect.Value{})
				}
			}
			for _, p := range ps {
				if old, ok := n.copie[p.k.Interface()]; !ok || old != p.e.Interface() {
					v.SetMapIndex(p.k, p.e)
				}
			}
			n.copie = copieDe(v)
			return
		}
		if n.entrees != nil && !dup {
			for ks := range n.entrees {
				if _, ok := neuf[ks]; !ok {
					if kv, ok := relue(ks, kt); ok {
						v.SetMapIndex(kv, reflect.Value{})
					}
				}
			}
		} else if v.Len() > 0 {
			v.Clear()
		}
		for _, p := range ps {
			if n.entrees == nil || dup || n.entrees[p.ks] != p.vs {
				v.SetMapIndex(p.k, p.e)
			}
		}
		if dup {
			n.entrees = nil
		} else {
			n.entrees = neuf
		}
		if n.simple {
			n.entrees, n.copie = nil, copieDe(v)
		}
	case 'd':
		x := d.entiers(corps, 2)
		if d.err != "" || x[0] > len(d.s) || x[1] > len(d.s) {
			d.echec("différentiel de map")
			return
		}
		type pose struct {
			k, e   reflect.Value
			ks, vs string
		}
		poses := make([]pose, 0, x[0])
		for i := 0; i < x[0] && d.err == ""; i++ {
			kv, ks := d.lu(kt)
			ev, vs := d.lu(et)
			poses = append(poses, pose{kv, ev, ks, vs})
		}
		// Retraits AVANT les poses : une clé `-0` posée et la clé `+0` retirée sont la même
		// clé pour Go — dans l'autre ordre, le retrait effaçait l'entrée tout juste posée.
		for i := 0; i < x[1] && d.err == ""; i++ {
			kv, ks := d.lu(kt)
			if d.err == "" {
				v.SetMapIndex(kv, reflect.Value{})
				delete(n.entrees, ks)
				if n.copie != nil {
					delete(n.copie, kv.Interface())
				}
				if n.copieT != nil {
					reflect.ValueOf(n.copieT).SetMapIndex(kv.Convert(n.rt.Key()), reflect.Value{})
				}
			}
		}
		if d.err != "" {
			return
		}
		for _, p := range poses {
			v.SetMapIndex(p.k, p.e)
			if n.entrees != nil {
				n.entrees[p.ks] = p.vs
			}
			if n.copie != nil {
				n.copie[p.k.Interface()] = p.e.Interface()
			}
			if n.copieT != nil {
				reflect.ValueOf(n.copieT).SetMapIndex(p.k.Convert(n.rt.Key()), p.e.Convert(n.rt.Elem()))
			}
		}
		if n.rapide != nil && n.copieT == nil {
			recopieRapide(n)
		}
	default:
		d.echec("contenu de map")
	}
}

// Mises à jour de nœuds, jusqu'à la fin du message.
func (d *dec) majs() {
	for d.err == "" && d.i < len(d.s) {
		c, corps := d.jeton()
		if c != 'x' {
			d.echec("mise à jour attendue")
			return
		}
		id := d.entier(corps)
		n := noeud(id)
		if n == nil || d.err != "" {
			d.echec("nœud inconnu")
			return
		}
		d.contenu(n)
		instantane(n)
		n.kids = nil
		d.touches = append(d.touches, id)
	}
}

// ───────────────────────────── Variables du paquet ─────────────────────────────

// Variables de premier niveau du code soumis, synchronisées à chaque appel (le harnais les lit et
// les modifie, le code soumis aussi). Celles qu'on ne peut pas transporter (fonction, canal…)
// sont exclues dès le départ, des deux côtés (liste rendue par le serveur à l'ouverture).
var (
	vars    []reflect.Value
	inclues []bool
	// Numéro RÉSERVÉ de chaque variable incluse, nœud partagé des deux côtés (101, 103… : au-
	// dessus des sentinelles, sous les numéros attribués) : `Ajoute(&Compteur)` vise la VRAIE
	// variable chez le serveur — synchronisée par valeur, elle y avait une copie indépendante
	// du pointeur, et l'une des deux écritures se perdait. 0 : au-delà, synchronisée par valeur.
	varIds []int
)

// Inscrit les variables incluses comme nœuds partagés (même numéro des deux côtés), après
// l'ouverture : leur contenu part au premier échange (instantané vide).
func partageVars() {
	varIds = make([]int, len(vars))
	for i, v := range vars {
		if id := 101 + 2*i; inclues[i] && id < 1000 && v.CanAddr() {
			inscrit(id, v.Addr())
			varIds[i] = id
		}
	}
}

func Vars(ptrs ...any) {
	for _, p := range ptrs {
		vars = append(vars, reflect.ValueOf(p).Elem())
	}
	inclues = make([]bool, len(vars))
}

// Type transportable (statiquement) : sans fonction, canal ni pointeur brut.
func transportable(t reflect.Type, vu map[reflect.Type]bool) bool {
	if vu[t] {
		return true
	}
	vu[t] = true
	switch t.Kind() {
	case reflect.Func, reflect.Chan, reflect.UnsafePointer:
		return false
	case reflect.Pointer, reflect.Slice, reflect.Array:
		return transportable(t.Elem(), vu)
	case reflect.Map:
		return transportable(t.Key(), vu) && transportable(t.Elem(), vu)
	case reflect.Struct:
		for i := 0; i < t.NumField(); i++ {
			if !transportable(t.Field(i).Type, vu) {
				return false
			}
		}
	}
	return true
}

func (e *enc) lesVars() {
	for i, v := range vars {
		if !inclues[i] {
			continue
		}
		if varIds != nil && varIds[i] > 0 {
			e.valeur(v.Addr()) // le nœud de la variable : son contenu suit s'il a changé
		} else {
			e.valeur(v)
		}
	}
}

// Variables NON synchronisées (le harnais ne les nomme pas) : elles restent chez le code
// soumis, mais peuvent garder un objet du harnais reçu à un appel précédent (registre,
// observateur : `registre = append(registre, c)`). Parcourues EN LECTURE seule, sans rien
// inscrire : tout nœud CONNU qu'elles atteignent est visité, ses changements reviennent au
// noteur (sinon `c.Solde += 10` fait plus tard par `Interets()` se perdait).
func (e *enc) lesAutres() {
	vu := map[cle]bool{}
	// Par leur ADRESSE : la variable elle-même peut être l'intérieur d'un nœud connu
	// (`Compteur()` rend `&compteur`, `Vue()` rend `tab[:]`) — le harnais qui écrit `*p = 5`
	// doit voir son écriture renvoyée au code soumis.
	for i, v := range vars {
		if !inclues[i] {
			e.chevauche(v)
			e.connus(v.Addr(), vu, 0)
		}
	}
	for _, v := range autres {
		e.chevauche(v)
		e.connus(v.Addr(), vu, 0)
	}
}

// Nœuds connus dont la région CHEVAUCHE la mémoire de la variable `v` (vue `tab[1:]` d'un
// tableau global, pointeur vers un champ d'une globale) : visités. Borné en pages parcourues.
func (e *enc) chevauche(v reflect.Value) {
	if len(pages) == 0 {
		return
	}
	a, t := v.Addr().Pointer(), v.Type().Size()
	if t == 0 {
		return
	}
	fin := (a + t - 1) >> pageBits
	for p, n := a>>pageBits, 0; p <= fin && n < 1<<16; p, n = p+1, n+1 {
		for _, id := range pages[p] {
			if nd := noeud(id); nd != nil && nd.base < a+t && a < nd.base+nd.taille {
				e.visite(id)
			}
		}
	}
}

// Variables du code soumis que le harnais ne nomme pas (serveur seulement : jamais au fil).
var autres []reflect.Value

func Autres(ptrs ...any) {
	for _, p := range ptrs {
		autres = append(autres, reflect.ValueOf(p).Elem())
	}
}

// Types des nœuds inscrits, et par type : peut-il ATTEINDRE l'un d'eux ? Le parcours des
// variables non synchronisées saute en O(1) ce qui ne le peut pas (un cache `map[int][]int` de
// 200 000 entrées coûtait 0,3 s par appel sans qu'aucun nœud `[]int` n'existe).
var (
	typesNoeuds = map[reflect.Type]bool{}
	// Types des sous-objets d'une région (pointé ou élément, puis champs et éléments de
	// tableau, sans traverser de pointeur) : un `*int` vers `&c.Solde` ou un `[]int` qui
	// partage le tableau d'une `Pile` vise l'INTÉRIEUR d'un nœud — il atteint ce nœud.
	typesInterieurs = map[reflect.Type]bool{}
	atteintConnu    = map[reflect.Type]bool{}
)

func releveInterieurs(t reflect.Type) bool {
	if typesInterieurs[t] {
		return false
	}
	typesInterieurs[t] = true
	switch t.Kind() {
	case reflect.Struct:
		for i := 0; i < t.NumField(); i++ {
			releveInterieurs(t.Field(i).Type)
		}
	case reflect.Array:
		releveInterieurs(t.Elem())
	}
	return true
}

func atteint(t reflect.Type) bool {
	if b, ok := atteintConnu[t]; ok {
		return b
	}
	b := atteintDe(t, map[reflect.Type]bool{})
	atteintConnu[t] = b
	return b
}

// Moindre point fixe : un type en cours de calcul (récursif) n'ajoute rien par lui-même.
func atteintDe(t reflect.Type, cours map[reflect.Type]bool) bool {
	if typesNoeuds[t] {
		return true
	}
	if cours[t] {
		return false
	}
	cours[t] = true
	switch t.Kind() {
	case reflect.Interface:
		return true // type dynamique inconnu : vu à la valeur
	case reflect.Pointer, reflect.Slice:
		return typesInterieurs[t.Elem()] || atteintDe(t.Elem(), cours)
	case reflect.Array:
		return atteintDe(t.Elem(), cours)
	case reflect.Map:
		return atteintDe(t.Key(), cours) || atteintDe(t.Elem(), cours)
	case reflect.Struct:
		for i := 0; i < t.NumField(); i++ {
			if atteintDe(t.Field(i).Type, cours) {
				return true
			}
		}
	}
	return false
}

func (e *enc) connus(v reflect.Value, vu map[cle]bool, prof int) {
	if !v.IsValid() || prof > profMax || !atteint(v.Type()) {
		return
	}
	switch v.Kind() {
	case reflect.Pointer, reflect.Slice, reflect.Map:
		if v.IsNil() {
			return
		}
		k := cleDe(v)
		if vu[k] {
			return
		}
		vu[k] = true
		if id, ok := ids[k]; ok {
			e.visite(id)
			return
		}
		if v.Kind() == reflect.Map {
			if sansNoeud(v.Type().Key()) && sansNoeud(v.Type().Elem()) {
				return
			}
			it := v.MapRange()
			for it.Next() {
				e.connus(it.Key(), vu, prof+1)
				e.connus(it.Value(), vu, prof+1)
			}
			return
		}
		// Pointeur ou slice vers l'INTÉRIEUR d'une région connue : la région est visitée.
		if v.Kind() == reflect.Pointer || v.Cap() > 0 {
			if id, _, ok := dedans(v.Pointer(), func(*info, uintptr) bool { return true }); ok {
				e.visite(id)
				return
			}
		}
		if v.Kind() == reflect.Pointer {
			e.connus(v.Elem(), vu, prof+1)
		} else if atteint(v.Type().Elem()) {
			// Jusqu'à la CAPACITÉ : `a := reg[:0]` vue d'abord (même clé que `reg`) ne doit
			// pas cacher les éléments que `reg` atteint.
			w := v.Slice3(0, v.Cap(), v.Cap())
			for i := 0; i < w.Len(); i++ {
				e.connus(w.Index(i), vu, prof+1)
			}
		}
	case reflect.Interface:
		e.connus(v.Elem(), vu, prof+1)
	case reflect.Struct:
		for i := 0; i < v.NumField(); i++ {
			e.connus(v.Field(i), vu, prof+1)
		}
	case reflect.Array:
		for i := 0; i < v.Len(); i++ {
			e.connus(v.Index(i), vu, prof+1)
		}
	}
}

func (d *dec) lesVars() {
	for i, v := range vars {
		if !inclues[i] || d.err != "" {
			continue
		}
		if varIds != nil && varIds[i] > 0 {
			// Pointeur lu puis écarté : la variable est mise à jour EN PLACE par son nœud.
			d.valeur(reflect.New(v.Addr().Type()).Elem())
		} else {
			d.valeur(v)
		}
	}
}

// ───────────────────────────── Serveur (processus du code soumis) ─────────────────────────────

type entree struct {
	f        reflect.Value
	variadic bool
}

var entrees = map[string]entree{}

// Fonction (ou instanciation `Max[int]`) : sa clé au fil, sa valeur.
func Fonction(nom string, f any) {
	v := reflect.ValueOf(f)
	entrees[nom] = entree{v, v.Type().IsVariadic()}
}

// Méthode déclarée sur R (`Rect`, `*Pile[int]`) : expression de méthode `(*Pile[int]).Empiler`.
func Methode[R any](nom string, f any) {
	Fonction(Nom[R]()+"."+nom, f)
}

var sortie = bufio.NewWriterSize(os.Stdout, 1<<16)

func repond(id, etat, corps string) {
	// Une seule écriture, saut de ligne AVANT : la sortie du code soumis partage ce flux.
	sortie.WriteString("\n" + id + "|" + etat + "|" + corps + "\n")
	sortie.Flush()
}

func Sert() {
	suite = 1000
	lecteur := bufio.NewReaderSize(os.Stdin, 1<<16)
	for {
		ligne, err := lecteur.ReadString('\n')
		if err != nil {
			return
		}
		champs := strings.SplitN(strings.TrimRight(ligne, "\r\n"), "|", 4)
		if len(champs) != 4 || len(champs[0]) != 32 {
			continue
		}
		id := champs[0]
		etat, corps := traite(champs[1], champs[2], champs[3])
		repond(id, etat, corps)
	}
}

func refus(msg string) (string, string) { return "er", hex.EncodeToString([]byte(msg)) }

func traite(op, cleHex, corps string) (etat, rep string) {
	defer func() {
		if r := recover(); r != nil {
			etat, rep = refus(fmt.Sprint(r))
		}
	}()
	if op == "v" {
		// Ouverture : quelles variables voyagent, et leur valeur initiale.
		var marques strings.Builder
		for i, v := range vars {
			inclues[i] = transportable(v.Type(), map[reflect.Type]bool{})
			if inclues[i] {
				marques.WriteString("1")
			} else {
				marques.WriteString("0")
			}
		}
		partageVars()
		e := nouvelEnc()
		e.lesVars()
		e.vide()
		if e.err != "" {
			return refus(e.err)
		}
		return "ok", marques.String() + "|" + e.texte()
	}
	b, err := hex.DecodeString(cleHex)
	ent, ok := entrees[string(b)]
	if err != nil || !ok {
		return refus("entrée inconnue du code soumis : " + string(b))
	}
	t := ent.f.Type()
	d := &dec{s: corps}
	d.lesVars()
	args := make([]reflect.Value, t.NumIn())
	for i := range args {
		args[i] = reflect.New(t.In(i)).Elem()
		d.valeur(args[i])
	}
	d.majs()
	if d.err != "" {
		return refus("requête illisible : " + d.err)
	}
	// Nœuds atteints AVANT l'appel : un nœud que l'appel détache (`l.Tete = l.Tete.Suiv` après
	// `l.Tete.V = -1`) ne l'est plus des racines, mais le harnais peut le garder.
	avant := nouvelEnc()
	avant.muet, avant.releve = 1, true
	avant.lesVars()
	for _, a := range args {
		avant.valeur(a)
	}
	avant.lesAutres()
	avant.vide()
	var res []reflect.Value
	if ent.variadic {
		res = ent.f.CallSlice(args)
	} else {
		res = ent.f.Call(args)
	}
	e := nouvelEnc()
	e.suivi = true
	e.lesVars()
	for _, a := range args {
		e.valeur(a)
	}
	for _, r := range res {
		e.valeur(r)
	}
	e.enRacines = true
	e.lesAutres()
	e.enRacines = false
	// Nœuds de la requête que les racines n'atteignent plus : leurs changements reviennent aussi.
	for _, id := range d.touches {
		e.visite(id)
	}
	for _, id := range avant.file {
		e.visite(id)
	}
	e.vide()
	if e.err != "" {
		return refus(e.err)
	}
	// Nœuds que le code soumis GARDE (fermeture des racines de lesAutres par les arêtes de ce
	// parcours) : le noteur les renvoie à l'appel suivant s'il les a changés, même hors des
	// arguments (`c.Solde = 50; Total()`). Ni tout l'historique des nœuds (quadratique), ni
	// tout ce que la réponse a parcouru (une grande structure tenue et modifiée par le harnais
	// repartait à chaque appel) : le coût d'un appel reste celui de l'état gardé.
	garde, dans := []int{}, map[int]bool{}
	for _, id := range e.racines {
		if !dans[id] {
			dans[id] = true
			garde = append(garde, id)
		}
	}
	for i := 0; i < len(garde); i++ {
		n := noeud(garde[i])
		if n == nil || n.aGen != e.gen {
			continue
		}
		for _, k := range e.aretes[n.aDeb:n.aFin] {
			if !dans[k] {
				dans[k] = true
				garde = append(garde, k)
			}
		}
	}
	var ids strings.Builder
	for i, id := range garde {
		if i > 0 {
			ids.WriteByte(',')
		}
		ids.WriteString(itoa(id))
	}
	return "ok", ids.String() + "|" + e.texte()
}

// ───────────────────────────── Noteur ─────────────────────────────

var (
	verrou  sync.Mutex
	lecteur = bufio.NewReaderSize(os.Stdin, 1<<16)
	gardes  []int // nœuds que le code soumis garde (dernière réponse), renvoyés s'ils changent
)

func nouvelId() string {
	b := make([]byte, 16)
	rand.Read(b)
	return hex.EncodeToString(b)
}

// Envoi d'une requête, attente de SA réponse : seule une ligne portant l'identifiant de cet appel
// compte (le code noté partage le flux, il pourrait devancer la question).
func envoie(op, cle, corps string) string {
	id := nouvelId()
	// Saut de ligne AVANT : un fmt.Print du harnais sans fin de ligne s'y collait.
	canal.WriteString("\n" + id + "|" + op + "|" + hex.EncodeToString([]byte(cle)) + "|" + corps + "\n")
	for {
		ligne, err := lecteur.ReadString('\n')
		if err != nil {
			panic("processus etudiant termine")
		}
		ligne = strings.TrimRight(ligne, "\r\n")
		if !strings.HasPrefix(ligne, id+"|") {
			continue
		}
		reste := ligne[len(id)+1:]
		if strings.HasPrefix(reste, "ok|") {
			return reste[3:]
		}
		if strings.HasPrefix(reste, "er|") {
			b, _ := hex.DecodeString(reste[3:])
			panic("appel refuse par le code soumis : " + string(b))
		}
		panic("reponse illisible du code soumis")
	}
}

func ouvre() {
	rep := envoie("v", "", "")
	parts := strings.SplitN(rep, "|", 2)
	if len(parts) != 2 || len(parts[0]) != len(vars) {
		panic("reponse illisible du code soumis")
	}
	for i := range vars {
		inclues[i] = parts[0][i] == '1'
	}
	partageVars()
	d := &dec{s: parts[1]}
	d.lesVars()
	d.majs()
	if d.err != "" {
		panic("reponse illisible du code soumis : " + d.err)
	}
}

// Appel d'une entrée du code soumis. `args` : pointeurs vers le receveur et les arguments ;
// `res` : pointeurs vers les résultats.
func Appel(cle string, args []any, res []any) {
	verrou.Lock()
	defer verrou.Unlock()
	e := nouvelEnc()
	e.lesVars()
	for _, a := range args {
		e.valeur(reflect.ValueOf(a).Elem())
	}
	// Nœuds que le code soumis GARDE (liste de sa dernière réponse), même hors des arguments :
	// le harnais a pu y écrire (registre `var comptes []*Compte`, pointeur vers une globale, vue
	// d'une tranche) — sans cela, `c.Solde = 50; Total()` voyait 0 au serveur et une réponse
	// juste échouait. Seuls les nœuds changés depuis leur instantané partent.
	for _, id := range gardes {
		e.visite(id)
	}
	e.vide()
	if e.err != "" {
		panic("valeur non transmissible au code soumis : " + e.err)
	}
	rep := envoie("c", cle, e.texte())
	// Liste des nœuds gardés, avant le premier `|` : bornée et filtrée (le serveur est le
	// processus du code soumis) — un numéro inconnu est ignoré par visite.
	if i := strings.IndexByte(rep, '|'); i >= 0 {
		gardes = gardes[:0]
		for _, f := range strings.Split(rep[:i], ",") {
			if id, err := strconv.Atoi(f); err == nil && id > 0 && len(gardes) < len(noeuds) {
				gardes = append(gardes, id)
			}
		}
		rep = rep[i+1:]
	} else {
		panic("reponse illisible du code soumis : liste des nœuds gardés absente")
	}
	d := &dec{s: rep}
	d.lesVars()
	for _, a := range args {
		d.valeur(reflect.ValueOf(a).Elem())
	}
	for _, r := range res {
		d.valeur(reflect.ValueOf(r).Elem())
	}
	d.majs()
	if d.err != "" {
		panic("reponse illisible du code soumis : " + d.err)
	}
}

// Point d'entrée du noteur : ouverture, harnais (panique rattrapée, relayée sans saut de ligne
// et bornée), puis le nonce sur stderr s'il a rendu vrai.
// Canal des requêtes du NOTEUR : le vrai stdout, saisi par Note avant le harnais, dont
// `os.Stdout` pointe ensuite vers os.DevNull — un fmt.Println de débogage du prof (« ATTENDU
// 42 ») partait sinon dans le tube du processus étudiant, qui pouvait le lire. Stderr (nonce,
// diagnostic) saisi de même : un `os.Stderr = …` du harnais ne le détourne pas.
var canal = os.Stdout

func Note(harnais func() bool, nonce string) {
	canal = os.Stdout
	erreur := os.Stderr
	if nul, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0); err == nil {
		os.Stdout = nul
	}
	ok := false
	func() {
		defer func() {
			if r := recover(); r != nil {
				brut := fmt.Sprint(r)
				if len(brut) > 4096 {
					fin := 4096
					for fin > 0 && brut[fin]&0xC0 == 0x80 {
						fin--
					}
					brut = brut[:fin] + "...(message tronque)"
				}
				brut = strings.NewReplacer("\n", " ", "\r", " ").Replace(brut)
				fmt.Fprintln(erreur, "[MOODIT] harnais:", brut)
				ok = false
			}
		}()
		ouvre()
		ok = harnais()
	}()
	if ok {
		fmt.Fprintln(erreur)
		fmt.Fprintln(erreur, nonce)
		os.Exit(0)
	}
	os.Exit(1)
}
