import React, { useEffect, useState } from 'react';
import styles from './QuizEditor.module.css';
import { EditorFooter } from './EditorShell';
import { usePointerReorder } from '../../hooks/usePointerReorder';
import { GripVertical } from '../../assets/GripVertical';
import { Pencil } from '../../assets/Pencil';
import { Plus } from '../../assets/Plus';
import { TrashCan } from '../../assets/TrashCan';
import { Spinner } from '../Spinner/Spinner';
import { QUESTION_TYPE_LABELS, type Question, type Quiz } from '../../types/domain';
import { type QuizMetaDraft } from './editorTypes';
import { defaultQuizFormLabels, type QuizFormLabels } from './quizFormLabels';

/**
 * Délai avant d'annoncer la vérification des harnais : un enregistrement ordinaire (aucun harnais
 * à vérifier) répond bien avant, et n'affiche donc rien (pas de texte furtif ni de sursaut du
 * panneau, pas d'annonce fausse aux lecteurs d'écran).
 */
export const CHECKING_NOTICE_DELAY_MS = 800;

interface QuizFormBodyProps {
  quiz: Quiz;
  /** Quiz en cours de création (libellé du bouton « Créer le quiz »). */
  isNew?: boolean;
  saving?: boolean;
  /** Textes (surcharge partielle des défauts). */
  labels?: Partial<QuizFormLabels>;
  /** Annule (bouton « Annuler ») : retour à la liste — pas de fermeture. */
  onCancel: () => void;
  /** Signalé au 1er changement de méta (titre / interrupteurs) → suivi « modifié ». */
  onDirty?: () => void;
  onSaveMeta: (meta: QuizMetaDraft) => void;
  /**
   * Méta en cours de saisie (non enregistrées), remontées juste avant d'ouvrir l'éditeur de
   * question : ce corps est alors démonté, et le parent les garde en mémoire pour que le titre
   * et les interrupteurs survivent au retour (ils ne sont persistés qu'à « Enregistrer »).
   */
  onStashMeta?: (meta: QuizMetaDraft) => void;
  onAddQuestion: () => void;
  onEditQuestion: (question: Question) => void;
  onDeleteQuestion: (question: Question) => void;
  onReorderQuestions: (questionIds: number[]) => void;
}

/** Interrupteur on/off (Publié, Quiz du jour). */
function Toggle({
  label,
  hint,
  on,
  onToggle,
}: {
  label: string;
  /** Explication, en infobulle et en description accessible. */
  hint?: string;
  on: boolean;
  onToggle: () => void;
}): React.ReactElement {
  return (
    <button
      type="button"
      className={styles.toggle}
      role="switch"
      aria-checked={on}
      title={hint}
      aria-description={hint}
      onClick={onToggle}
    >
      <span className={[styles.toggleTrack, on ? styles.toggleOn : ''].filter(Boolean).join(' ')}>
        <span className={styles.toggleKnob} />
      </span>
      {label}
    </button>
  );
}

/**
 * Corps « Modifier le quiz » (ou « Nouveau quiz ») : méta (titre, Publié, Quiz du
 * jour) + liste réordonnable des questions avec badges, points et actions.
 * L'ajout / l'édition / la suppression de question sont délégués au parent.
 * Rendu dans la coquille commune (`EditorShell`) par `QuizEditor`.
 */
export function QuizFormBody({
  quiz,
  isNew,
  saving,
  labels,
  onCancel,
  onDirty,
  onSaveMeta,
  onStashMeta,
  onAddQuestion,
  onEditQuestion,
  onDeleteQuestion,
  onReorderQuestions,
}: QuizFormBodyProps): React.ReactElement {
  const t = { ...defaultQuizFormLabels, ...labels };
  const [title, setTitle] = useState(quiz.title);
  const [isPublished, setIsPublished] = useState(!!quiz.isPublished);
  const [isDaily, setIsDaily] = useState(!!quiz.isDaily);
  const [allowRetry, setAllowRetry] = useState(!!quiz.allowRetry);
  // Absent (nouveau quiz, ancien backend) : relecture, le défaut de la BD.
  const [manualReview, setManualReview] = useState(quiz.manualReview !== false);

  const questions = quiz.questions ?? [];
  // Réordonnancement souris + tactile, cf. usePointerReorder. La rangée entière se
  // saisit à la souris (onRowPointerDown) ; la poignée couvre aussi le tactile.
  const { order, draggingId, onGripPointerDown, onRowPointerDown } = usePointerReorder(
    questions.map((q) => q.id),
    onReorderQuestions
  );
  /** Mobile : ligne dont les actions (éditer/supprimer) sont révélées au tap. */
  const [revealedId, setRevealedId] = useState<number | null>(null);

  const byId = new Map(questions.map((q) => [q.id, q]));
  const ordered = order.map((id) => byId.get(id)).filter((q): q is Question => !!q);

  /** Quitte vers l'éditeur de question en conservant d'abord les méta saisies (cf. onStashMeta). */
  const leaveToQuestion = (open: () => void) => {
    onStashMeta?.({ title, isPublished, isDaily, allowRetry, manualReview });
    open();
  };

  const totalPoints = questions.reduce((s, q) => s + q.totalScore, 0);
  const canSave = title.trim() !== '';

  // Enregistrement en cours : il peut durer plusieurs minutes (vérification des harnais d'un
  // quiz publié, #116). Quitter la page n'annule pas l'écriture côté serveur — un nouvel essai
  // de création ferait un doublon : le navigateur demande confirmation.
  useEffect(() => {
    if (!saving) return undefined;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [saving]);

  // État « vérification des harnais » : seulement si l'attente dure (cf. CHECKING_NOTICE_DELAY_MS).
  const [slowSave, setSlowSave] = useState(false);
  useEffect(() => {
    if (!saving) return undefined;
    const timer = window.setTimeout(() => setSlowSave(true), CHECKING_NOTICE_DELAY_MS);
    return () => {
      window.clearTimeout(timer);
      setSlowSave(false);
    };
  }, [saving]);

  return (
    <>
      {/* Inerte pendant l'enregistrement : une modification faite pendant l'attente (titre,
          question ouverte, supprimée, réordonnée) était écrasée sans avertissement par la
          réponse, qui remet la liste à la version envoyée et revient à la liste. */}
      <div className={styles.formBody} inert={saving} aria-busy={saving || undefined}>
        <label className={styles.field}>
          <span className={styles.fieldLabel}>{t.titleLabel}</span>
          <input
            className={styles.input}
            value={title}
            maxLength={128}
            placeholder={t.titlePlaceholder}
            onChange={(e) => {
              onDirty?.();
              setTitle(e.target.value);
            }}
          />
        </label>

        <div className={styles.toggles}>
          <Toggle
            label={t.published}
            on={isPublished}
            onToggle={() => {
              onDirty?.();
              setIsPublished((v) => !v);
            }}
          />
          <Toggle
            label={t.daily}
            on={isDaily}
            onToggle={() => {
              onDirty?.();
              setIsDaily((v) => !v);
            }}
          />
          <Toggle
            label={t.allowRetry}
            on={allowRetry}
            onToggle={() => {
              onDirty?.();
              setAllowRetry((v) => !v);
            }}
          />
          <Toggle
            label={t.manualReview}
            hint={t.manualReviewHint}
            on={manualReview}
            onToggle={() => {
              onDirty?.();
              setManualReview((v) => !v);
            }}
          />
        </div>

        <hr className={styles.divider} />

        <div className={styles.sectionBar}>
          <span className={styles.sectionTitle}>
            {t.questionsSection} <span className={styles.sectionMeta}>{t.points(totalPoints)}</span>
          </span>
          <button type="button" className={styles.addLinkButton} onClick={() => leaveToQuestion(onAddQuestion)}>
            <Plus width={14} height={14} /> {t.addQuestion}
          </button>
        </div>

        <div className={[styles.list, styles.questionList].join(' ')}>
          {ordered.map((question) => (
            <div
              key={question.id}
              data-reorder-id={question.id}
              className={[
                styles.listRow,
                draggingId === question.id ? styles.listRowDragging : '',
              ]
                .filter(Boolean)
                .join(' ')}
              onPointerDown={(e) => onRowPointerDown(e, question.id)}
              // Mobile : tap sur la ligne pour révéler/masquer ses actions.
              onClick={() => setRevealedId((id) => (id === question.id ? null : question.id))}
            >
              <span
                className={styles.grip}
                aria-hidden
                onPointerDown={(e) => onGripPointerDown(e, question.id)}
                onClick={(e) => e.stopPropagation()}
              >
                <GripVertical width={16} height={16} />
              </span>
              <div className={styles.rowBody}>
                <div className={styles.rowTitleLine}>
                  <span className={[styles.badge, styles.badgeType].join(' ')}>
                    {QUESTION_TYPE_LABELS[question.qType]}
                  </span>
                  <span className={[styles.badge, styles.badgePoints].join(' ')}>
                    {t.points(question.totalScore)}
                  </span>
                </div>
                <span className={styles.rowSub}>{firstLine(question.prompt, t.noPrompt)}</span>
              </div>
              <div
                className={[
                  styles.rowActions,
                  revealedId === question.id ? styles.rowActionsRevealed : '',
                ]
                  .filter(Boolean)
                  .join(' ')}
              >
                <button
                  type="button"
                  className={styles.iconButton}
                  aria-label={t.editQuestionAria}
                  onClick={(e) => {
                    e.stopPropagation();
                    leaveToQuestion(() => onEditQuestion(question));
                  }}
                >
                  <Pencil width={15} height={15} />
                </button>
                <button
                  type="button"
                  className={[styles.iconButton, styles.iconButtonDanger].join(' ')}
                  aria-label={t.deleteQuestionAria}
                  onClick={(e) => {
                    e.stopPropagation();
                    onDeleteQuestion(question);
                  }}
                >
                  <TrashCan width={15} height={15} />
                </button>
              </div>
            </div>
          ))}
        </div>
      </div>

      <EditorFooter>
        {/* Toujours présente (région annoncée par les lecteurs d'écran à son remplissage), hors
            de la barre flex : vide, elle ne décale pas les boutons (gap). */}
        <div role="status" className={styles.footerStatus}>
          {saving && slowSave && isPublished ? t.checkingHarnesses : ''}
        </div>
        <div className={styles.footer}>
          <span className={styles.footerSpacer} />
          <button type="button" className={styles.ghostButton} disabled={saving} onClick={onCancel}>
            {t.cancel}
          </button>
          <button
            type="button"
            className={styles.primaryButton}
            disabled={!canSave || saving}
            onClick={() =>
              onSaveMeta({ title: title.trim(), isPublished, isDaily, allowRetry, manualReview })
            }
          >
            {saving ? <Spinner tone="current" size={16} /> : isNew ? t.create : t.save}
          </button>
        </div>
      </EditorFooter>
    </>
  );
}

/** Première ligne « parlante » du prompt Markdown (`fallback` si vide). */
function firstLine(prompt: string, fallback: string): string {
  const line = prompt
    .split('\n')
    .map((l) => l.trim())
    .find((l) => l.length > 0);
  return line ? line.replace(/^#+\s*/, '').replace(/[*`_]/g, '') : fallback;
}
