import React, { useCallback, useEffect, useRef, useState } from 'react';
import { DeleteConfirmationPopup } from '../DeleteConfirmationPopup/DeleteConfirmationPopup';
import { EditorShell } from './EditorShell';
import { ErrorPopup } from '../ErrorPopup/ErrorPopup';
import { QuizListBody } from './QuizListPopup';
import { ReviewAttemptsBody } from './ReviewAttemptsBody';
import { QuizFormBody } from './QuizFormPopup';
import { QuestionFormBody } from './QuestionFormPopup';
import { HarnessBody } from './HarnessPopup';
import { QuestionTestBody } from './QuestionTestPopup';
import {
  type Language,
  type Question,
  type QuestionTypeOption,
  type Quiz,
} from '../../types/domain';
import {
  FALLBACK_LANGUAGES,
  QuizSaveRejectedError,
  defaultHarness,
  draftToQuestion,
  emptyQuestionDraft,
  questionToDraft,
  type QuestionDraft,
  type QuizEditorHandlers,
  type QuizMetaDraft,
} from './editorTypes';
import {
  defaultQuizEditorLabels,
  type QuizEditorLabelsBundle,
} from './quizEditorLabels';

interface QuizEditorProps {
  /** Cours édité (pour le titre/sous-titre des popups). */
  courseId: number;
  /** Sous-titre contextuel (« Algèbre linéaire · 201-NYC-05 »). */
  courseSubtitle?: string;
  /** Quiz initiaux du cours. */
  quizzes: Quiz[];
  /** Langages disponibles pour les questions Code. */
  languages?: Language[];
  /** Ferme tout l'éditeur. */
  onClose: () => void;
  /** Handlers CRUD (API-ready). Sans eux, l'éditeur opère en mémoire (mock). */
  handlers?: QuizEditorHandlers;
  /**
   * Notifie le parent quand la LISTE des quiz change de façon définitive
   * (création enregistrée, méta mises à jour, suppression, réordre) — pour
   * synchroniser la sidebar. Émis UNIQUEMENT aux commits : ni pendant l'édition
   * d'un quiz (quiz temporaire de création, édits de questions), ni à l'annulation.
   */
  onQuizzesChange?: (quizzes: Quiz[]) => void;
  /** Libellés (coquille + surcharges par sous-popup). Défauts FR sinon. */
  labels?: QuizEditorLabelsBundle;
}

type View =
  | { kind: 'list' }
  // Tentatives « à revoir » d'un quiz (#116) : empilée sur la liste (chevron retour).
  | { kind: 'review'; quizId: number }
  | { kind: 'form'; quizId: number; isNew: boolean }
  // `quizIsNew` = le QUIZ parent est-il en création (à préserver au retour au form) ;
  // `isNew` = la QUESTION est-elle en création.
  | { kind: 'question'; quizId: number; quizIsNew: boolean; draft: QuestionDraft; isNew: boolean }
  // Harnais de test (question Code) : page empilée sur la question, porte le brouillon
  // courant (édits en cours) pour ne rien perdre à l'aller-retour.
  | { kind: 'harness'; quizId: number; quizIsNew: boolean; draft: QuestionDraft; isNew: boolean }
  // Prévisualisation « Tester » : page empilée qui rend la question comme un étudiant.
  | { kind: 'test'; quizId: number; quizIsNew: boolean; draft: QuestionDraft; isNew: boolean };

type Pending =
  | { kind: 'quiz'; id: number; title: string }
  | { kind: 'question'; quizId: number; id: number };

/**
 * Remet `list` dans l'ordre d'ids `ids` (retour arrière d'un réordre refusé) en gardant ses
 * PROPRES entrées : un quiz complet chargé entre-temps (détail du formulaire, avec ses questions)
 * n'est pas remplacé par la version de la liste. Un quiz retiré entre-temps reste absent ; un quiz
 * ajouté entre-temps (absent de `ids`) garde sa place relative, après ceux de `ids`.
 */
function restoreQuizOrder(list: Quiz[], ids: number[]): Quiz[] {
  const byId = new Map(list.map((q) => [q.id, q]));
  const known = new Set(ids);
  return [
    ...ids.flatMap((id) => {
      const q = byId.get(id);
      return q ? [q] : [];
    }),
    ...list.filter((q) => !known.has(q.id)),
  ];
}

/** Insère/remplace un quiz dans une liste (pur) — réutilisé par l'état ET la notif parent. */
function upsertInList(list: Quiz[], quiz: Quiz): Quiz[] {
  const i = list.findIndex((q) => q.id === quiz.id);
  if (i < 0) return [...list, quiz];
  const next = [...list];
  // Le détail d'édition et la réponse d'enregistrement ne portent pas le compteur « à revoir »
  // (#116), propre à la liste : on garde celui de l'entrée remplacée.
  next[i] = { reviewAttemptCount: list[i].reviewAttemptCount, ...quiz };
  return next;
}

/**
 * Orchestrateur de l'éditeur de quiz (enseignant) : empile les popups
 * liste → formulaire de quiz → éditeur de question (+ harnais) et les
 * confirmations de suppression. Conserve une copie de travail des quiz pour que
 * tout soit visible immédiatement, et délègue la persistance aux `handlers`.
 */
export function QuizEditor({
  courseId,
  courseSubtitle,
  quizzes: initialQuizzes,
  languages,
  onClose,
  handlers = {},
  onQuizzesChange,
  labels,
}: QuizEditorProps): React.ReactElement {
  const t = { ...defaultQuizEditorLabels, ...labels?.shell };
  // Pas de cache d'affichage : si un fetch est câblé, on démarre VIDE puis on remplit
  // au retour du fetch — on N'affiche PAS les quiz « publiés » de la sidebar
  // (`initialQuizzes`), qui sont périmés. Sans fetch (mode mémoire pur), on s'appuie
  // sur initialQuizzes comme avant.
  const [quizzes, setQuizzes] = useState<Quiz[]>(handlers.onFetchQuizzes ? [] : initialQuizzes);
  // Chargement de la liste en cours (vrai tant que le 1er fetch n'a pas répondu) :
  // évite d'afficher une liste vide « définitive » à la place du chargement.
  const [loadingQuizzes, setLoadingQuizzes] = useState(handlers.onFetchQuizzes != null);
  const [view, setView] = useState<View>({ kind: 'list' });
  // Vue courante lue par les rappels asynchrones (réponse d'une relance arrivée après un retour).
  const viewRef = useRef(view);
  useEffect(() => {
    viewRef.current = view;
  });
  // Liste COURANTE des quiz, en avance sur l'état tant que le rendu n'a pas eu lieu. Écrite
  // UNIQUEMENT par applyQuizzes (jamais recopiée depuis l'état dans un effet : un effet en retard
  // y remettrait la liste d'un rendu antérieur, effaçant une écriture faite entre-temps).
  const quizzesRef = useRef(quizzes);
  /**
   * SEUL chemin d'écriture de la liste des quiz : applique `change` à la liste COURANTE (la ref,
   * pas l'état du dernier rendu ni une liste capturée avant un `await`), met la ref ET l'état à
   * jour ensemble, et renvoie le résultat (pour que la sidebar reçoive exactement ce qu'affiche
   * l'éditeur). Toute écriture passe par ici : deux suites asynchrones du même lot, sans rendu
   * entre elles (détail d'un quiz puis réordre refusé, compteur « à revoir » puis retour arrière,
   * lecture de liste puis réordre…), voient chacune le résultat de l'autre. Une seule écriture
   * hors de ce chemin (`setQuizzes(prev => …)` ou partir de `quizzes`) suffit à faire perdre une
   * mise à jour — jusqu'à un quiz sans ses questions, que « Enregistrer » viderait au serveur.
   * Calcul hors updater `setState` (StrictMode l'appellerait deux fois). Stable (ne lit que la
   * ref et le setter), donc utilisable dans un effet.
   */
  const applyQuizzes = useCallback((change: (list: Quiz[]) => Quiz[]): Quiz[] => {
    const next = change(quizzesRef.current);
    quizzesRef.current = next;
    setQuizzes(next);
    return next;
  }, []);
  /** Quiz `id` dans la liste COURANTE (la ref) : pour les gestionnaires, jamais pendant le rendu. */
  const currentQuiz = (id: number) => quizzesRef.current.find((q) => q.id === id);
  // Quiz dont le détail est en cours de chargement (clic sur le crayon) : pilote le
  // spinner du crayon dans la liste, le temps de `onFetchQuiz`.
  const [openingQuizId, setOpeningQuizId] = useState<number | null>(null);
  const [pendingDelete, setPendingDelete] = useState<Pending | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Échec de chargement du détail d'un quiz (clic sur le crayon) : affiché en POPUP, PAS en
  // inline dans le formulaire — on reste sur la liste. `retryEdit` rejoue l'ouverture.
  const [loadFailedQuiz, setLoadFailedQuiz] = useState<Quiz | null>(null);
  // Modifications non enregistrées dans la session d'édition (méta, brouillon de question,
  // ajout/suppression/réordre de question, harnais). Pilote la confirmation de perte de
  // données à la fermeture (X / clic extérieur) et au retour (chevron).
  const [dirty, setDirty] = useState(false);
  // Action de fermeture/retour en attente de confirmation (perte de données), ou null.
  const [pendingDiscard, setPendingDiscard] = useState<(() => void) | null>(null);
  const markDirty = useCallback(() => setDirty(true), []);

  // AUCUN cache : l'éditeur refetch la liste COMPLÈTE (brouillons compris) à CHAQUE
  // fois que la vue liste s'affiche — à l'ouverture ET au retour depuis l'édition/
  // création d'un quiz. `initialQuizzes` (quiz publiés, venue de la sidebar) sert
  // d'affichage immédiat le temps du fetch.
  const fetchQuizzes = handlers.onFetchQuizzes;
  const showingList = view.kind === 'list';
  // Relecture DEMANDÉE de la liste (cf. markRegraded) : elle passe par cet effet, qui annule
  // une lecture devenue périmée — vue quittée, ou lecture plus récente lancée entre-temps.
  const [listReload, setListReload] = useState(0);
  // Génération de la lecture de liste en cours. L'annulation par l'effet n'a lieu qu'au rendu
  // suivant : après le détail chargé par openEdit (suite asynchrone, rendu différé), une réponse
  // de liste arrivée avant ce rendu remplaçait le quiz complet par sa version sans questions, et
  // un enregistrement aurait supprimé ces questions. openEdit l'invalide donc tout de suite.
  const listReadGen = useRef(0);
  const invalidateListRead = () => {
    listReadGen.current += 1;
  };

  // Réordres des quiz (cf. reorderQuizzes). Les PATCH partent L'UN APRÈS L'AUTRE (file
  // `reorderQueueRef`) : le serveur les reçoit dans l'ordre des gestes, donc le dernier réussi est
  // l'ordre enregistré. Sans cette file, deux PATCH en vol pouvaient arriver dans le désordre et
  // aucun retour arrière n'aurait su quel ordre le serveur garde.
  // Génération du réordre le plus récent : seul son échec rétablit un ordre (et affiche l'erreur).
  const reorderGenRef = useRef(0);
  // Génération du dernier réordre dont le PATCH a répondu (égale à reorderGenRef : aucun en vol).
  const reorderSettledGenRef = useRef(0);
  const reorderQueueRef = useRef<Promise<void>>(Promise.resolve());
  // Dernier ordre CONFIRMÉ par le serveur (ids) : lu au chargement de la liste, puis remplacé à
  // chaque PATCH réussi. C'est l'ordre rétabli quand le réordre le plus récent est refusé.
  const confirmedOrderRef = useRef<number[]>(
    handlers.onFetchQuizzes ? [] : initialQuizzes.map((q) => q.id)
  );
  useEffect(() => {
    if (!fetchQuizzes || !showingList) return;
    const gen = ++listReadGen.current;
    let cancelled = false;
    // Génération de réordre au DÉPART de la lecture, ou -1 si un PATCH de réordre est alors en
    // vol (la lecture peut être servie avant ou après son commit : son ordre est incertain).
    const startReorderGen =
      reorderSettledGenRef.current === reorderGenRef.current ? reorderGenRef.current : -1;
    // État de chargement posé avant le fetch asynchrone (pattern fetch-in-effect assumé).
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setLoadingQuizzes(true);
    Promise.resolve(fetchQuizzes(courseId))
      .then((all) => {
        if (!cancelled && gen === listReadGen.current) {
          // L'ORDRE lu n'est fiable que si aucun réordre n'était en vol au départ ni n'a été
          // lancé depuis (la liste reste réordonnable pendant le chargement) : sinon la lecture
          // a pu être servie avant le commit du PATCH, et son ordre (ancien) écraserait l'ordre
          // affiché, déjà remonté à la sidebar, et l'ordre confirmé rétabli en cas de refus.
          // Dans ce cas on prend le contenu lu (méta, compteurs « à revoir ») dans l'ordre
          // courant ; la réponse du PATCH (ou du suivant) dira l'ordre retenu.
          // Dans les deux cas, via applyQuizzes : la ref suit la liste lue tout de suite, sinon une
          // suite asynchrone du même lot (PATCH refusé, suppression, création) repartirait de la
          // liste d'avant la lecture et effacerait le contenu lu.
          if (startReorderGen === reorderGenRef.current) {
            applyQuizzes(() => all);
            confirmedOrderRef.current = all.map((q) => q.id);
          } else {
            // Liste COURANTE (ref), pour garder l'ordre affiché.
            applyQuizzes((list) => restoreQuizOrder(all, list.map((q) => q.id)));
          }
        }
      })
      .catch(() => {
        /* échec : on garde la liste affichée */
      })
      .finally(() => {
        if (!cancelled) setLoadingQuizzes(false);
      });
    return () => {
      cancelled = true;
    };
  }, [courseId, fetchQuizzes, showingList, listReload, applyQuizzes]);

  // Langages : AUCUN cache. Chaque accès à une question Code refetch les langages
  // (« fetch tout le temps »). `effectiveLanguages` = langages chargés > prop ; sinon
  // repli FALLBACK_LANGUAGES (Python + C) appliqué côté enfants (param par défaut /
  // harnessLanguageName).
  const [loadedLanguages, setLoadedLanguages] = useState<Language[] | null>(null);
  const fetchLanguages = handlers.onFetchLanguages;
  const requestLanguages = useCallback(() => {
    if (!fetchLanguages) return;
    Promise.resolve(fetchLanguages())
      .then((langs) => setLoadedLanguages(langs))
      .catch(() => {
        /* échec : on pourra réessayer au prochain accès */
      });
  }, [fetchLanguages]);
  const effectiveLanguages = loadedLanguages ?? languages;

  // Types de question : AUCUN cache. Chaque ouverture d'un éditeur de question refetch
  // les types. Repli (param par défaut côté QuestionFormBody) sinon.
  const [questionTypes, setQuestionTypes] = useState<QuestionTypeOption[] | null>(null);
  const fetchQuestionTypes = handlers.onFetchQuestionTypes;
  const requestQuestionTypes = useCallback(() => {
    if (!fetchQuestionTypes) return;
    Promise.resolve(fetchQuestionTypes())
      .then((types) => setQuestionTypes(types))
      .catch(() => {
        /* échec : on pourra réessayer à la prochaine ouverture */
      });
  }, [fetchQuestionTypes]);

  /** Générateur d'ids temporaires (mode mock) : négatifs, jamais en collision. */
  const tmpId = useRef(-1);
  const nextTmpId = () => tmpId.current--;

  /**
   * Instantané de la liste des quiz pris à l'OUVERTURE du formulaire (création ou
   * édition). « Annuler » y revient → toutes les modifications de la session
   * (méta, ajout/édition/suppression de questions, quiz créé) sont défaites.
   * Mis à null une fois le quiz enregistré (les changements deviennent définitifs).
   */
  const snapshotRef = useRef<Quiz[] | null>(null);

  /** Quiz `id` dans l'état RENDU : pour le rendu seulement (les gestionnaires lisent currentQuiz). */
  const quizById = (id: number) => quizzes.find((q) => q.id === id);
  const upsertQuiz = (quiz: Quiz) => applyQuizzes((list) => upsertInList(list, quiz));

  // ───────────────────────────── Quiz (liste) ─────────────────────────────

  // Ouverture de quiz la plus récente (crayon) : seule elle peut encore naviguer.
  const openGenRef = useRef(0);

  async function openEdit(quiz: Quiz) {
    setError(null);
    setLoadFailedQuiz(null);
    setDirty(false); // nouvelle session d'édition : rien de modifié encore
    // Instantané « Annuler » : pris seulement quand le formulaire s'ouvre (ici sans chargement,
    // plus bas à l'arrivée du détail). Pris au clic, il restait en place après un détail en échec
    // ou abandonné, et le retour arrière d'un réordre l'aurait remonté à la sidebar (périmé).
    if (!handlers.onFetchQuiz) snapshotRef.current = quizzesRef.current;
    // AUCUN cache : on refetch le détail (questions) du quiz à CHAQUE ouverture.
    let full = quiz;
    if (handlers.onFetchQuiz) {
      const gen = ++openGenRef.current;
      // Vue d'où part l'ouverture (la liste). Pendant le chargement, la liste reste utilisable :
      // pastille « à revoir », « Créer un quiz », crayon d'un autre quiz. Le détail arrivé après
      // un tel choix ne doit pas le défaire (la vue choisie remplacée par le formulaire de ce
      // quiz) ; un retour à la liste entre-temps compte aussi comme un choix (nouvelle vue).
      const listView = viewRef.current;
      const stillOpening = () => gen === openGenRef.current && viewRef.current === listView;
      setOpeningQuizId(quiz.id); // spinner sur le crayon de CE quiz pendant le fetch
      try {
        full = await handlers.onFetchQuiz(quiz.id);
      } catch {
        // Échec : on NE navigue PAS vers le formulaire (sinon message inline). On reste sur la
        // liste et on remonte un popup d'erreur (avec « Réessayer ») — sauf si l'enseignant est
        // passé à autre chose entre-temps.
        if (stillOpening()) setLoadFailedQuiz(quiz);
        return;
      } finally {
        // Spinner d'une ouverture plus récente (autre crayon) : laissé en place.
        if (gen === openGenRef.current) setOpeningQuizId(null);
      }
      // Ouverture abandonnée : le détail ne sert qu'au formulaire, on le jette sans toucher à la
      // liste — invalider sa lecture en cours (dont celle demandée par markRegraded pour recaler
      // la pastille) y laisserait des données périmées.
      if (!stillOpening()) return;
      invalidateListRead();
      // Instantané pris sur la liste ACTUELLE : pendant le chargement, la liste a pu changer
      // (réordre des quiz) ; un instantané pris au clic l'aurait défait à l'« Annuler ».
      snapshotRef.current = quizzesRef.current;
      upsertQuiz(full);
    }
    setView({ kind: 'form', quizId: full.id, isNew: false });
  }

  /**
   * L'enseignant quitte la liste (création, pastille « à revoir ») ou demande la suppression d'un
   * quiz : l'ouverture en cours (crayon)
   * est abandonnée tout de suite, spinner compris. Sinon le crayon restait désactivé au retour
   * jusqu'à la réponse du détail, qui n'ouvrait alors plus rien.
   */
  function abandonOpening() {
    openGenRef.current += 1;
    setOpeningQuizId(null);
  }

  function openCreate() {
    abandonOpening();
    setDirty(false); // nouvelle session : le quiz vierge n'est pas « modifié » tant qu'on ne saisit rien
    snapshotRef.current = quizzesRef.current; // liste SANS le nouveau quiz : « Annuler » le retire
    const draft: Quiz = {
      id: nextTmpId(),
      title: '',
      isPublished: false,
      isDaily: false,
      questions: [],
    };
    upsertQuiz(draft);
    setView({ kind: 'form', quizId: draft.id, isNew: true });
  }

  function reorderQuizzes(quizIds: number[]) {
    // Entrées de la liste COURANTE (ref) : ce rappel est celui du dernier rendu (lu par ref au
    // relâchement du glissement), et une lecture de liste ou un détail appliqués depuis, sans
    // rendu, seraient sinon écrasés par les entrées de ce rendu.
    const next = applyQuizzes((list) =>
      quizIds.map((id) => list.find((q) => q.id === id)!).filter(Boolean)
    );
    onQuizzesChange?.(next); // commit optimiste : la sidebar reflète le nouvel ordre
    if (!handlers.onReorderQuizzes) return;
    const persist = handlers.onReorderQuizzes;
    const gen = ++reorderGenRef.current;
    // Mis en file derrière le PATCH précédent (cf. reorderQueueRef) : jamais deux en vol.
    const run = reorderQueueRef.current.then(async () => {
      try {
        await persist(courseId, quizIds);
        reorderSettledGenRef.current = gen;
        confirmedOrderRef.current = quizIds;
      } catch {
        reorderSettledGenRef.current = gen;
        // Un réordre plus récent est en file : c'est lui qui décide de l'ordre final (réussi, il
        // garde son ordre ; refusé, il rétablit l'ordre confirmé). Revenir ici à l'ordre d'avant
        // CE geste effacerait le plus récent, ou afficherait un ordre jamais enregistré.
        if (gen !== reorderGenRef.current) return;
        // Échec du plus récent (ex. 403 : pas les droits) : on REVIENT au dernier ordre confirmé
        // par le serveur (liste + sidebar) et on remonte l'erreur en POPUP, plutôt que de laisser
        // un réordre fantôme non persisté. Des ids seulement : la liste capturée (méta seulement)
        // écraserait un quiz complet chargé pendant le PATCH (crayon), et « Enregistrer » enverrait
        // un quiz sans questions. Seul l'ORDRE revient, sur l'état COURANT (cf. restoreQuizOrder) ;
        // l'instantané « Annuler » d'un formulaire ouvert entre-temps aussi, sinon il rétablirait
        // l'ordre refusé.
        const ids = confirmedOrderRef.current;
        const restored = applyQuizzes((list) => restoreQuizOrder(list, ids));
        if (snapshotRef.current) snapshotRef.current = restoreQuizOrder(snapshotRef.current, ids);
        // Sidebar : l'état enregistré, pas la copie de travail. Formulaire ouvert (instantané non
        // nul seulement pendant une session d'édition), c'est l'instantané : sans le brouillon d'un
        // quiz en création ni les questions modifiées en mémoire. Sinon, la liste courante.
        onQuizzesChange?.(snapshotRef.current ?? restored);
        setError(t.reorderError);
      }
    });
    // La file ne doit jamais rester rejetée : une exception levée hors du `try` (ex. par le
    // `onQuizzesChange` du parent dans le retour arrière) rejetterait `run`, et chaque `.then`
    // suivant sauterait son PATCH — plus aucun réordre ne partirait. On l'absorbe ici.
    reorderQueueRef.current = run.catch(() => {});
  }

  async function saveQuizMeta(quizId: number, isNew: boolean, meta: QuizMetaDraft) {
    setSaving(true);
    setError(null);
    try {
      const current = currentQuiz(quizId);
      // UN SEUL appel : méta du formulaire + questions éditées en mémoire pendant
      // la session. C'est le point de centralisation de la persistance. On estampille
      // `orderIndex` (= Question.order_index) selon la position FINALE dans le tableau :
      // l'ordre d'affichage (réordres en mémoire compris) est ainsi explicitement
      // persisté, sans dépendre de l'ordre d'insertion côté backend.
      const payload: Quiz = {
        ...current,
        id: quizId,
        ...meta,
        questions: (current?.questions ?? []).map((q, i) => ({ ...q, orderIndex: i })),
      };
      // Après l'`await`, on part de la liste COURANTE (applyQuizzes) et on ne remplace que ce
      // quiz : un réordre refusé pendant l'appel a rétabli l'ordre, que la liste capturée au clic
      // (ordre refusé) aurait remis dans la liste et dans la sidebar.
      let next: Quiz[];
      if (isNew && handlers.onCreateQuiz) {
        const created = await handlers.onCreateQuiz(courseId, payload);
        // Réconcilie le quiz temporaire avec la version persistée (ids serveur).
        next = applyQuizzes((list) => list.map((q) => (q.id === quizId ? created : q)));
      } else {
        const saved = !isNew ? await handlers.onUpdateQuiz?.(quizId, payload) : undefined;
        next = applyQuizzes((list) => upsertInList(list, saved ?? payload));
      }
      // Enregistré : les changements de la session deviennent définitifs, et l'éditeur remonte
      // d'un cran, à la liste des quiz, comme la question et le harnais après leur
      // « Enregistrer » (#201). En cas d'échec, on reste sur le formulaire, saisie conservée.
      snapshotRef.current = null;
      setDirty(false);
      setView({ kind: 'list' });
      // commit : remonte la liste (nouveau quiz / titre / statut / questions à jour).
      onQuizzesChange?.(next);
    } catch (e) {
      // Refus métier de core (taille d'un code ou d'un harnais…) : son message nomme la question
      // à corriger, alors que « Réessayez » ferait renvoyer le même quiz.
      setError(
        e instanceof QuizSaveRejectedError
          ? e.reason
            ? {
                tooLarge: t.saveTooLarge,
                checkUnavailable: t.saveCheckUnavailable,
                checkRunning: t.saveCheckRunning,
                checkBusy: t.saveCheckBusy,
              }[e.reason]
            : e.message
          : t.saveError
      );
    } finally {
      setSaving(false);
    }
  }

  async function confirmDelete() {
    if (!pendingDelete) return;
    const target = pendingDelete;
    setPendingDelete(null);
    try {
      if (target.kind === 'quiz') {
        await handlers.onDeleteQuiz?.(target.id);
        // Liste COURANTE (cf. saveQuizMeta) : un réordre refusé pendant l'appel a rétabli l'ordre.
        const next = applyQuizzes((list) => list.filter((q) => q.id !== target.id));
        onQuizzesChange?.(next); // commit : retire le quiz de la sidebar
      } else {
        // Suppression EN MÉMOIRE : persistée à l'« Enregistrer » du quiz.
        const quiz = currentQuiz(target.quizId);
        if (quiz) {
          upsertQuiz({ ...quiz, questions: (quiz.questions ?? []).filter((x) => x.id !== target.id) });
          setDirty(true); // suppression de question en mémoire → session modifiée
        }
      }
    } catch {
      setError(t.deleteError);
    }
  }

  // ─────────────────────────────── Questions ───────────────────────────────

  function openAddQuestion(quizId: number, quizIsNew: boolean) {
    setView({
      kind: 'question',
      quizId,
      quizIsNew,
      draft: emptyQuestionDraft('single_choice'),
      isNew: true,
    });
  }

  function openEditQuestion(quizId: number, quizIsNew: boolean, question: Question) {
    setView({ kind: 'question', quizId, quizIsNew, draft: questionToDraft(question), isNew: false });
  }

  // Enregistre une question EN MÉMOIRE : aucun appel API ici. La persistance se
  // fait en un seul coup à l'« Enregistrer » du quiz (cf. saveQuizMeta), qui envoie
  // méta + questions. « Annuler » du formulaire défait donc proprement ces édits.
  function saveQuestion(quizId: number, quizIsNew: boolean, draft: QuestionDraft) {
    const quiz = currentQuiz(quizId);
    if (!quiz) return;
    // `effectiveLanguages` (langages chargés > prop) et `questionTypes` (chargés via
    // l'API) permettent de résoudre le langage ET le `qTypeId` (Q_Type.id) du payload.
    const saved = draftToQuestion(
      draft,
      draft.id ?? nextTmpId(),
      effectiveLanguages,
      questionTypes ?? undefined
    );
    const existing = quiz.questions ?? [];
    const i = existing.findIndex((q) => q.id === saved.id);
    const questions = i < 0 ? [...existing, saved] : existing.map((q) => (q.id === saved.id ? saved : q));
    upsertQuiz({ ...quiz, questions });
    setDirty(true); // question ajoutée/éditée en mémoire → session modifiée
    setError(null);
    // Retour au formulaire en préservant le statut « nouveau quiz ».
    setView({ kind: 'form', quizId, isNew: quizIsNew });
  }

  // Réordonne EN MÉMOIRE : le nouvel ordre est persisté à l'« Enregistrer » du quiz.
  function reorderQuestions(quizId: number, questionIds: number[]) {
    const quiz = currentQuiz(quizId);
    if (!quiz) return;
    const map = new Map((quiz.questions ?? []).map((q) => [q.id, q]));
    upsertQuiz({ ...quiz, questions: questionIds.map((id) => map.get(id)!).filter(Boolean) });
    setDirty(true); // réordre en mémoire → session modifiée
  }

  /**
   * Annule l'édition du quiz (bouton « Annuler » ET chevron retour) : restaure
   * l'instantané pris à l'ouverture du formulaire — donc TOUTES les modifications
   * de la session sont défaites (création, méta, ajout/édition de questions) — et
   * revient à la liste, sans fermer l'éditeur. Identique en création et en édition.
   */
  function cancelForm() {
    const snapshot = snapshotRef.current;
    if (snapshot) {
      applyQuizzes(() => snapshot);
      snapshotRef.current = null;
    }
    setDirty(false); // session abandonnée → plus rien de « modifié »
    setView({ kind: 'list' });
  }

  /**
   * Une relance est partie : un « à revoir » de moins sur la pastille du quiz (#116). Seulement
   * si la vue « à revoir » de ce quiz est encore affichée : revenu à la liste avant la réponse,
   * l'enseignant a déjà un compte relu au serveur, que le décompte fausserait.
   */
  function markRegraded(quizId: number) {
    if (viewRef.current.kind !== 'review' || viewRef.current.quizId !== quizId) {
      // Revenu à la LISTE pendant la relance : sa lecture a pu être servie avant que la relance
      // soit enregistrée, et garder un « à revoir » de trop. On la relit une fois la relance
      // acceptée — par l'effet de liste, jamais directement : une réponse arrivée après
      // l'ouverture d'un quiz y remplaçait le quiz complet par sa version sans questions, et un
      // enregistrement aurait supprimé ces questions au serveur. (Ailleurs, le retour à la
      // liste la relira de toute façon.)
      if (viewRef.current.kind === 'list') setListReload((n) => n + 1);
      return;
    }
    applyQuizzes((list) =>
      list.map((q) =>
        q.id === quizId
          ? { ...q, reviewAttemptCount: Math.max(0, (q.reviewAttemptCount ?? 0) - 1) }
          : q
      )
    );
  }

  /** Liste « à revoir » chargée : la pastille se recale sur ce que le serveur renvoie. */
  function setReviewCount(quizId: number, count: number) {
    applyQuizzes((list) =>
      list.map((q) => (q.id === quizId ? { ...q, reviewAttemptCount: count } : q))
    );
  }

  // ─────────────────────────────────── Rendu ───────────────────────────────────

  const activeQuiz = view.kind !== 'list' ? quizById(view.quizId) : null;

  // Fermeture/retour protégés : si des modifications ne sont pas enregistrées, on demande
  // confirmation (perte de données) avant d'exécuter réellement l'action.
  const requestDiscard = (action: () => void) => {
    if (dirty) setPendingDiscard(() => action);
    else action();
  };
  // Le retour de la vue « Tester » (prévisualisation) ne perd rien → jamais de confirmation.
  const backLosesData = view.kind !== 'list' && view.kind !== 'test' && view.kind !== 'review';

  // Identité de la vue affichée : sert à réinitialiser le défilement de la coquille
  // à chaque navigation (liste → quiz → question → harnais), pour ne pas hériter du
  // scroll de la vue précédente (ex. harnais ouvert depuis le bas du formulaire).
  const scrollResetKey =
    view.kind === 'list'
      ? 'list'
      : view.kind === 'review'
        ? `review-${view.quizId}`
      : view.kind === 'form'
        ? `form-${view.quizId}`
        : `${view.kind}-${view.quizId}-${view.draft.id ?? 'new'}`;

  // En-tête de la coquille selon la vue (la coquille est UNIQUE et persistante :
  // son contenu + sa taille changent, ce qui anime le resize au changement de vue).
  const shell =
    view.kind === 'list'
      ? {
          title: t.listTitle,
          subtitle: t.listSubtitle,
          onBack: undefined as (() => void) | undefined,
          width: '29rem',
          // La liste des quiz a son PROPRE défilement interne, plafonné à ~5 lignes (cf. .list) :
          // pas de défilement global du panneau (qui reste ainsi compact, mobile compris).
          scrollBody: false,
          desktopMaxVh: undefined as number | undefined,
        }
      : view.kind === 'review'
        ? {
            title: t.reviewTitle,
            subtitle: activeQuiz?.title,
            onBack: () => setView({ kind: 'list' }),
            width: '34rem',
            scrollBody: true,
            desktopMaxVh: 60,
          }
      : view.kind === 'form'
        ? {
            title: view.isNew ? t.newQuizTitle : t.editQuizTitle,
            subtitle: courseSubtitle,
            onBack: cancelForm,
            width: '34rem',
            // Contrairement à la liste des quiz (plafond interne à 5 lignes), le formulaire n'a
            // pas de défilement interne sur sa liste de questions : au-delà de quelques questions
            // le contenu débordait sans être atteignable. On fait défiler tout le corps (comme les
            // vues question/harnais/test), le pied restant épinglé.
            scrollBody: true,
            desktopMaxVh: 60,
          }
        : view.kind === 'question'
          ? {
              title: view.isNew ? t.newQuestionTitle : t.editQuestionTitle,
              subtitle: activeQuiz
                ? questionSubtitle(activeQuiz, view.draft, view.isNew, t.questionSubtitle)
                : undefined,
              onBack: () => setView({ kind: 'form', quizId: view.quizId, isNew: view.quizIsNew }),
              width: '34rem',
              // Éditeur de question : header + actions figés, corps défilant.
              scrollBody: true,
              // Desktop : limite la hauteur à 60vh (le corps défile au-delà).
              desktopMaxVh: 60,
            }
          : view.kind === 'harness'
            ? {
                // Page « Harnais de test » : empilée sur la question (chevron retour).
                title: t.harnessTitle,
                subtitle: activeQuiz
                  ? questionSubtitle(activeQuiz, view.draft, view.isNew, t.questionSubtitle)
                  : undefined,
                onBack: () =>
                  setView({
                    kind: 'question',
                    quizId: view.quizId,
                    quizIsNew: view.quizIsNew,
                    draft: view.draft,
                    isNew: view.isNew,
                  }),
                width: '34rem',
                // Corps défilant (les harnais + leurs zones de code peuvent dépasser).
                scrollBody: true,
                desktopMaxVh: 60,
              }
            : {
                // Page « Tester » : prévisualisation de la question (chevron retour).
                title: t.testTitle,
                subtitle: activeQuiz
                  ? questionSubtitle(activeQuiz, view.draft, view.isNew, t.questionSubtitle)
                  : undefined,
                onBack: () =>
                  setView({
                    kind: 'question',
                    quizId: view.quizId,
                    quizIsNew: view.quizIsNew,
                    draft: view.draft,
                    isNew: view.isNew,
                  }),
                width: '34rem',
                scrollBody: true,
                desktopMaxVh: 60,
              };

  return (
    <>
      <EditorShell
        title={shell.title}
        subtitle={shell.subtitle}
        // Chevron présent dans toutes les vues sauf la liste. `shell.onBack` n'est lu qu'au clic :
        // certaines actions de retour lisent une ref (instantané « Annuler »), ce qui est interdit
        // pendant le rendu (react-hooks/refs).
        onBack={
          view.kind === 'list'
            ? undefined
            : () => {
                const back = shell.onBack;
                if (!back) return;
                if (backLosesData) requestDiscard(back);
                else back();
              }
        }
        onClose={onClose}
        // Échap ferme l'éditeur depuis la liste des quiz et depuis les tentatives à revoir (aucune
        // saisie) : ailleurs (formulaire, question, harnais, test), il ferait perdre la saisie en
        // cours sans confirmation.
        closeOnEscape={view.kind === 'list' || view.kind === 'review'}
        // Enregistrement en cours : aucune sortie avant la réponse (pas de fausse alerte
        // « Modifications non enregistrées » pendant qu'elles sont justement enregistrées).
        busy={saving}
        // Croix et clic sur le fond : confirmation si des modifications ne sont pas enregistrées.
        onCloseGuard={requestDiscard}
        width={shell.width}
        scrollBody={shell.scrollBody}
        desktopMaxVh={shell.desktopMaxVh}
        scrollResetKey={scrollResetKey}
      >
        {view.kind === 'list' && (
          <QuizListBody
            quizzes={quizzes}
            loading={loadingQuizzes}
            openingQuizId={openingQuizId}
            labels={labels?.list}
            onCreate={openCreate}
            onEdit={openEdit}
            onDelete={(quiz) => {
              // La confirmation de suppression est un autre choix : l'ouverture en cours (crayon)
              // est abandonnée, quel que soit le quiz visé. Sinon le détail arrivé pendant la
              // confirmation ouvrait le formulaire derrière elle (et un « Annuler » ressuscitait
              // le quiz supprimé), ou arrivé après la suppression réinsérait le quiz supprimé.
              // Confirmation annulée : le crayon est déjà libre, l'enseignant peut recliquer.
              abandonOpening();
              setPendingDelete({ kind: 'quiz', id: quiz.id, title: quiz.title });
            }}
            onReview={
              handlers.onFetchReviewAttempts && handlers.onRegradeAttempt
                ? (quiz) => {
                    abandonOpening();
                    setView({ kind: 'review', quizId: quiz.id });
                  }
                : undefined
            }
            onReorder={reorderQuizzes}
          />
        )}

        {view.kind === 'review' &&
          handlers.onFetchReviewAttempts &&
          handlers.onRegradeAttempt && (
            <ReviewAttemptsBody
              quizId={view.quizId}
              onFetch={handlers.onFetchReviewAttempts}
              onRegrade={handlers.onRegradeAttempt}
              onManualGrade={handlers.onManualGradeAttempt}
              onRegraded={() => markRegraded(view.quizId)}
              onLoaded={(count) => setReviewCount(view.quizId, count)}
              onError={(kind) =>
                setError(
                  kind === 'load'
                    ? t.reviewLoadError
                    : kind === 'grade'
                      ? t.manualGradeError
                      : t.regradeError,
                )
              }
              labels={labels?.review}
            />
          )}

        {view.kind === 'form' && activeQuiz && (
          <QuizFormBody
            quiz={activeQuiz}
            isNew={view.isNew}
            saving={saving}
            labels={labels?.form}
            onCancel={cancelForm}
            onDirty={markDirty}
            onSaveMeta={(meta) => saveQuizMeta(view.quizId, view.isNew, meta)}
            // Méta saisies gardées EN MÉMOIRE pendant l'édition d'une question (le formulaire
            // est démonté) ; « Annuler » les défait via l'instantané, comme les questions.
            // Entrée COURANTE (ref) plutôt que celle du rendu, comme toute écriture de la liste.
            onStashMeta={(meta) =>
              upsertQuiz({ ...(currentQuiz(view.quizId) ?? activeQuiz), ...meta })
            }
            onAddQuestion={() => openAddQuestion(view.quizId, view.isNew)}
            onEditQuestion={(q) => openEditQuestion(view.quizId, view.isNew, q)}
            onDeleteQuestion={(q) => setPendingDelete({ kind: 'question', quizId: view.quizId, id: q.id })}
            onReorderQuestions={(ids) => reorderQuestions(view.quizId, ids)}
          />
        )}

        {view.kind === 'question' && activeQuiz && (
          <QuestionFormBody
            draft={view.draft}
            isNew={view.isNew}
            saving={saving}
            languages={effectiveLanguages}
            onRequestLanguages={requestLanguages}
            questionTypes={questionTypes ?? undefined}
            onRequestQuestionTypes={requestQuestionTypes}
            labels={labels?.question}
            onCancel={() => setView({ kind: 'form', quizId: view.quizId, isNew: view.quizIsNew })}
            onDirty={markDirty}
            onSave={(draft) => saveQuestion(view.quizId, view.quizIsNew, draft)}
            onManageHarness={(draft) =>
              setView({
                kind: 'harness',
                quizId: view.quizId,
                quizIsNew: view.quizIsNew,
                draft,
                isNew: view.isNew,
              })
            }
            onTest={(draft) =>
              setView({
                kind: 'test',
                quizId: view.quizId,
                quizIsNew: view.quizIsNew,
                draft,
                isNew: view.isNew,
              })
            }
          />
        )}

        {view.kind === 'harness' &&
          activeQuiz &&
          (() => {
            const langs = effectiveLanguages ?? FALLBACK_LANGUAGES;
            const questionLang = langs.find((l) => l.id === view.draft.languageId);
            const harnessLang = resolveHarnessLanguage(view.draft.languageId, langs);
            return (
              <HarnessBody
                testCases={view.draft.testCases ?? []}
                harnessLanguage={harnessLang}
                defaultHarnessCode={defaultHarness(questionLang, harnessLang)}
                onRequestLanguages={requestLanguages}
                labels={labels?.harness}
                onCancel={() =>
                  setView({
                    kind: 'question',
                    quizId: view.quizId,
                    quizIsNew: view.quizIsNew,
                    draft: view.draft,
                    isNew: view.isNew,
                  })
                }
                onSave={(testCases) => {
                  markDirty(); // harnais modifié → session modifiée
                  setView({
                    kind: 'question',
                    quizId: view.quizId,
                    quizIsNew: view.quizIsNew,
                    draft: { ...view.draft, testCases },
                    isNew: view.isNew,
                  });
                }}
              />
            );
          })()}

        {view.kind === 'test' && activeQuiz && (
          <QuestionTestBody
            draft={view.draft}
            languages={effectiveLanguages}
            onRequestLanguages={requestLanguages}
            onEvaluateCode={handlers.onEvaluateCode}
            onRunCode={handlers.onRunCode}
            labels={labels?.test}
          />
        )}
      </EditorShell>

      {pendingDelete && (
        <DeleteConfirmationPopup
          title={pendingDelete.kind === 'quiz' ? t.deleteQuizTitle : t.deleteQuestionTitle}
          content={pendingDelete.kind === 'quiz' ? t.deleteQuizBody : t.deleteQuestionBody}
          onDeleteConfirmation={confirmDelete}
          onClose={() => setPendingDelete(null)}
        />
      )}

      {/* Confirmation de PERTE DE DONNÉES : fermeture (X / clic extérieur) ou retour (chevron)
          alors que des modifications ne sont pas enregistrées. */}
      {pendingDiscard && (
        <DeleteConfirmationPopup
          title={t.discardTitle}
          content={t.discardBody}
          labels={{ cancel: t.discardCancel, confirm: t.discardConfirm }}
          onDeleteConfirmation={() => {
            const action = pendingDiscard;
            setPendingDiscard(null);
            action();
          }}
          onClose={() => setPendingDiscard(null)}
        />
      )}

      {loadFailedQuiz && (
        <ErrorPopup
          content={t.loadError}
          onClose={() => setLoadFailedQuiz(null)}
          onRetry={() => {
            const quiz = loadFailedQuiz;
            setLoadFailedQuiz(null);
            void openEdit(quiz);
          }}
        />
      )}

      {/* Erreurs de sauvegarde / suppression (quiz ou question) : en POPUP, pas en inline dans
          le formulaire. Le formulaire reste ouvert dessous → l'utilisateur peut réessayer. */}
      {error && (
        <ErrorPopup content={error} onClose={() => setError(null)} />
      )}
    </>
  );
}

/**
 * Langage dans lequel s'écrivent les harnais d'une question (pour la coloration ET le
 * squelette d'un nouveau harnais) : le langage de la question peut désigner un AUTRE langage
 * de harnais via `Language.harnessLanguageId` (sinon = le langage de la question lui-même).
 */
function resolveHarnessLanguage(
  languageId: number | undefined,
  languages: Language[]
): Language | undefined {
  const questionLang = languages.find((l) => l.id === languageId);
  if (!questionLang) return undefined;
  const harnessLang =
    questionLang.harnessLanguageId != null
      ? languages.find((l) => l.id === questionLang.harnessLanguageId)
      : undefined;
  return harnessLang ?? questionLang;
}

/** Sous-titre de l'éditeur de question : « Question # » (via le formatter de labels). */
function questionSubtitle(
  quiz: Quiz,
  draft: QuestionDraft,
  isNew: boolean,
  format: (index: number) => string
): string {
  const questions = quiz.questions ?? [];
  if (isNew) return format(questions.length + 1);
  const index = questions.findIndex((q) => q.id === draft.id);
  return format(index >= 0 ? index + 1 : questions.length + 1);
}
