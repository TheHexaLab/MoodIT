// Paquet moodit_rt : runtime du chemin RPC Go (#116), copié tel quel dans le module du NOTEUR et
// dans celui du SERVEUR (code soumis). Le fichier généré de chaque côté (bouchons, table des
// entrées) ne fait que nommer les déclarations du code soumis : tout le reste vit ici, dans un
// paquet à part, où aucun nom de premier niveau du code soumis (`func len`, `type error`…) ne
// masque un identifiant prédéclaré.
//
// Le fil transporte un GRAPHE de valeurs guidé par les types statiques (réflexion), champs non
// exportés compris (unsafe). Pointeurs, maps et tableaux sous-jacents des slices sont des NŒUDS
// à numéro PERSISTANT, connus des deux côtés : impairs créés par le noteur, pairs par le serveur,
// gardés vivants (une adresse n'est jamais réutilisée pour un autre nœud). À chaque appel, chaque
// côté parcourt ce que ses racines atteignent (variables du paquet, receveur, arguments,
// résultats — et, au retour, les nœuds de la requête) et n'envoie que les nœuds dont la mémoire a
// changé depuis le dernier échange (instantané d'octets ; plage d'octets modifiée seulement pour
// un type sans pointeur). Le noteur réécrit ses nœuds EN PLACE : identité des pointeurs, partage,
// cycles, mutations à travers un pointeur, une map ou une slice — la sémantique de valeur et de
// référence du code soumis, sans poignée, et sans retransporter à chaque appel une structure qui
// grandit (10 000 empilements : O(n) au lieu de O(n²)).
package moodit_rt

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"fmt"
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
// instanciations), les scalaires et quelques composés courants. Même table des deux côtés : les
// deux fichiers générés l'enregistrent depuis le même inventaire. Clé : reflect.Type.String(),
// identique des deux côtés (paquet `main` de part et d'autre).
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
}

// Erreur dont le type n'est pas au fil (errors.New, fmt.Errorf…) : son message voyage.
type Erreur struct{ Msg string }

func (e *Erreur) Error() string { return e.Msg }

var typeErreur = reflect.TypeOf((*error)(nil)).Elem()

// ───────────────────────────── Nœuds persistants ─────────────────────────────

type cle struct {
	p uintptr
	t reflect.Type
	n int
}

// État d'un côté : nœud local ↔ numéro, nœuds gardés vivants, instantané de leur mémoire au
// dernier échange (absent pour une map : toujours renvoyée).
type info struct {
	v    reflect.Value
	snap []byte // nil : jamais échangé (ou map)
	// Enfants (numéros) relevés avec la mémoire `snap` : un nœud inchangé depuis n'est pas
	// reparcouru par réflexion, ses enfants sont visités directement. nil : à relever.
	kids []int
	vu   int // numéro du dernier message qui l'a visité
}

var (
	ids    = map[cle]int{}
	noeuds = map[int]*info{}
	suite  = -1 // noteur : 1, 3, 5… ; le serveur le passe à 0 (2, 4, 6…)
	gen    int
)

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

func instantane(n *info) {
	if b := octets(n.v); b != nil {
		n.snap = append(n.snap[:0], b...)
	}
}

// ───────────────────────────── Codage ─────────────────────────────

const profMax = 200000

type enc struct {
	b    strings.Builder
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
}

func nouvelEnc() *enc {
	gen++
	return &enc{gen: gen}
}

func (e *enc) ecris(s string) {
	if e.muet == 0 {
		e.b.WriteString(s)
	}
}

func (e *enc) echec(msg string) {
	if e.err == "" {
		e.err = msg
	}
}

// Numéro du nœud `v` (attribué s'il est nouveau) ; visité une fois par message.
func (e *enc) noeud(v reflect.Value) int {
	k := cleDe(v)
	id, ok := ids[k]
	if !ok {
		id = nouveauNum()
		ids[k] = id
		noeuds[id] = &info{v: fige(v)}
	}
	if e.kids != nil {
		*e.kids = append(*e.kids, id)
	}
	e.visite(id)
	return id
}

func (e *enc) visite(id int) {
	if n := noeuds[id]; n != nil && n.vu != e.gen {
		n.vu = e.gen
		e.file = append(e.file, id)
	}
}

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
		if e.muet > 0 && brut(v.Type()) {
			return
		}
		e.ecris("{")
		for i := 0; i < v.NumField(); i++ {
			e.valeur(v.Field(i))
		}
		e.ecris("}")
	case reflect.Array:
		if e.muet > 0 && brut(v.Type()) {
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
		id := e.noeud(v)
		e.ecris("p" + strconv.Itoa(id) + ";")
	case reflect.Slice:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		id := e.noeud(v.Slice3(0, v.Cap(), v.Cap()))
		e.ecris("l" + strconv.Itoa(id) + "," + strconv.Itoa(v.Len()) + "," + strconv.Itoa(v.Cap()) + ";")
	case reflect.Map:
		if v.IsNil() {
			e.ecris("n;")
			return
		}
		id := e.noeud(v)
		e.ecris("m" + strconv.Itoa(id) + ";")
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

// Contenu d'un nœud. `avant` : instantané au dernier échange (nil s'il est nouveau pour l'autre
// côté). Type sans pointeur : seule la plage d'octets modifiée part.
func (e *enc) contenu(v reflect.Value, avant []byte) {
	switch v.Kind() {
	case reflect.Pointer:
		if brut(v.Type().Elem()) {
			e.plage(octets(v), avant)
			return
		}
		e.valeur(v.Elem())
	case reflect.Slice:
		if brut(v.Type().Elem()) {
			e.plage(octets(v), avant)
			return
		}
		e.ecris("c" + strconv.Itoa(v.Cap()) + ":")
		for i := 0; i < v.Cap(); i++ {
			e.valeur(v.Index(i))
		}
	case reflect.Map:
		e.ecris("e" + strconv.Itoa(v.Len()) + ":")
		it := v.MapRange()
		for it.Next() {
			e.valeur(it.Key())
			e.valeur(it.Value())
		}
	}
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
	e.ecris("R" + strconv.Itoa(lo) + "," + strconv.Itoa(hi) + ":" + hex.EncodeToString(cur[lo:hi]) + ";")
}

// File des nœuds visités : les nœuds modifiés depuis le dernier échange partent (`x<n>:…`), les
// autres sont seulement parcourus (leurs enfants peuvent avoir changé). Ordre de découverte : un
// nœud nouveau pour l'autre côté y est toujours nommé avant son contenu.
func (e *enc) vide() {
	for i := 0; i < len(e.file) && e.err == ""; i++ {
		id := e.file[i]
		n := noeuds[id]
		v := n.v
		cur := octets(v)
		inchange := cur != nil && n.snap != nil && bytes.Equal(n.snap, cur)
		if !e.releve && !inchange {
			e.ecris("x" + strconv.Itoa(id) + ":")
			kids := []int{}
			e.kids = &kids
			e.contenu(v, n.snap)
			e.kids = nil
			instantane(n)
			if cur != nil {
				n.kids = kids
			}
			continue
		}
		if v.Kind() != reflect.Map && brut(v.Type().Elem()) {
			continue
		}
		if inchange && n.kids != nil {
			for _, k := range n.kids {
				e.visite(k)
			}
			continue
		}
		kids := []int{}
		e.kids = &kids
		e.muet++
		e.contenu(v, n.snap)
		e.muet--
		e.kids = nil
		if inchange {
			n.kids = kids
		}
	}
}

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

// Nœud `id` du type `t` : le connu, ou un nouveau, enregistré sous ce numéro.
func (d *dec) noeud(id int, t reflect.Type, cree func() reflect.Value) (reflect.Value, bool) {
	if n, ok := noeuds[id]; ok {
		if n.v.Type() != t {
			d.echec("nœud de type inattendu")
			return n.v, false
		}
		d.touches = append(d.touches, id)
		return n.v, true
	}
	v := cree()
	noeuds[id] = &info{v: v}
	ids[cleDe(v)] = id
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
	case c == 'l' && k == reflect.Slice:
		parts := strings.Split(corps, ",")
		if len(parts) != 3 {
			d.echec("slice")
			return
		}
		id, l, capa := d.entier(parts[0]), d.entier(parts[1]), d.entier(parts[2])
		if d.err != "" || l > capa || capa > 1<<31 {
			d.echec("slice")
			return
		}
		t := v.Type()
		// Tableau NOUVEAU : son contenu entier suit dans ce message — une capacité plus grande
		// que le message ne vient pas d'un vrai tableau (borne la mémoire allouée ici).
		if _, connu := noeuds[id]; !connu && t.Elem().Size() > 0 && capa > len(d.s) {
			d.echec("slice démesurée")
			return
		}
		n, ok := d.noeud(id, t, func() reflect.Value { return reflect.MakeSlice(t, capa, capa) })
		if !ok || d.err != "" || n.Cap() != capa {
			d.echec("slice")
			return
		}
		v.Set(n.Slice(0, l))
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
	parts := strings.Split(corps, ",")
	if len(parts) != 2 {
		d.echec("plage")
		return
	}
	lo, hi := d.entier(parts[0]), d.entier(parts[1])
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

func (d *dec) contenu(v reflect.Value) {
	switch v.Kind() {
	case reflect.Pointer:
		if brut(v.Type().Elem()) {
			d.plage(octets(v))
			return
		}
		d.valeur(v.Elem())
	case reflect.Slice:
		if brut(v.Type().Elem()) {
			d.plage(octets(v))
			return
		}
		c, corps := d.jeton()
		if c != 'c' || d.entier(corps) != v.Cap() {
			d.echec("contenu de slice")
			return
		}
		for i := 0; i < v.Cap() && d.err == ""; i++ {
			d.valeur(v.Index(i))
		}
	case reflect.Map:
		c, corps := d.jeton()
		l := d.entier(corps)
		if c != 'e' || d.err != "" || l > len(d.s) {
			d.echec("contenu de map")
			return
		}
		v.Clear()
		for i := 0; i < l && d.err == ""; i++ {
			kv := reflect.New(v.Type().Key()).Elem()
			ev := reflect.New(v.Type().Elem()).Elem()
			d.valeur(kv)
			d.valeur(ev)
			if d.err == "" {
				v.SetMapIndex(kv, ev)
			}
		}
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
		n, ok := noeuds[id]
		if !ok || d.err != "" {
			d.echec("nœud inconnu")
			return
		}
		d.contenu(n.v)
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
)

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
		if inclues[i] {
			e.valeur(v)
		}
	}
}

func (d *dec) lesVars() {
	for i, v := range vars {
		if inclues[i] && d.err == "" {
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
	suite = 0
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
		e := nouvelEnc()
		e.lesVars()
		e.vide()
		if e.err != "" {
			return refus(e.err)
		}
		return "ok", marques.String() + "|" + e.b.String()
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
	avant.vide()
	var res []reflect.Value
	if ent.variadic {
		res = ent.f.CallSlice(args)
	} else {
		res = ent.f.Call(args)
	}
	e := nouvelEnc()
	e.lesVars()
	for _, a := range args {
		e.valeur(a)
	}
	for _, r := range res {
		e.valeur(r)
	}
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
	return "ok", e.b.String()
}

// ───────────────────────────── Noteur ─────────────────────────────

var (
	verrou  sync.Mutex
	lecteur = bufio.NewReaderSize(os.Stdin, 1<<16)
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
	os.Stdout.WriteString("\n" + id + "|" + op + "|" + hex.EncodeToString([]byte(cle)) + "|" + corps + "\n")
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
	e.vide()
	if e.err != "" {
		panic("valeur non transmissible au code soumis : " + e.err)
	}
	rep := envoie("c", cle, e.b.String())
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
func Note(harnais func() bool, nonce string) {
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
				fmt.Fprintln(os.Stderr, "[MOODIT] harnais:", brut)
				ok = false
			}
		}()
		ouvre()
		ok = harnais()
	}()
	if ok {
		fmt.Fprintln(os.Stderr)
		fmt.Fprintln(os.Stderr, nonce)
		os.Exit(0)
	}
	os.Exit(1)
}
