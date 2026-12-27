import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, act } from '@testing-library/react';
import { QuizEditor } from './QuizEditor';
import { defaultQuizEditorLabels } from './quizEditorLabels';
import { defaultQuizListLabels } from './quizListLabels';
import { defaultQuizFormLabels } from './quizFormLabels';
import { defaultQuestionFormLabels } from './questionFormLabels';
import { defaultHarnessLabels } from './harnessLabels';
import { defaultReviewAttemptsLabels } from './reviewAttemptsLabels';
import { type Quiz, type QuestionTypeOption } from '../../types/domain';
import { QuizSaveRejectedError, type QuizEditorHandlers, type ReviewAttempt } from './editorTypes';
import './editorTestSetup';

afterEach(cleanup);

const editorT = defaultQuizEditorLabels;
const listT = defaultQuizListLabels;
const formT = defaultQuizFormLabels;
const qT = defaultQuestionFormLabels;
const hT = defaultHarnessLabels;
const reviewT = defaultReviewAttemptsLabels;

function makeQuiz(over: Partial<Quiz> = {}): Quiz {
  return {
    id: 1,
    title: 'Quiz A',
    isPublished: true,
    isDaily: false,
    questions: [],
    ...over,
  };
}

const QUESTION_TYPES: QuestionTypeOption[] = [
  { id: 10, slug: 'true_false', label: 'Vrai/Faux' },
  { id: 11, slug: 'single_choice', label: 'Choix unique' },
  { id: 15, slug: 'coding', label: 'Code' },
];

function renderEditor(over: Partial<React.ComponentProps<typeof QuizEditor>> = {}) {
  const onClose = vi.fn();
  const props: React.ComponentProps<typeof QuizEditor> = {
    courseId: 42,
    quizzes: [makeQuiz()],
    onClose,
    ...over,
  };
  const utils = render(<QuizEditor {...props} />);
  return { onClose, ...utils };
}

/** L'énoncé (MarkdownEditor) rend un textarea aria-label « Éditeur Markdown ». */
function promptField() {
  return screen.getByLabelText('Éditeur Markdown') as HTMLTextAreaElement;
}

describe('QuizEditor — vue liste', () => {
  it('rend la liste des quiz (mode mémoire, sans fetch)', () => {
    renderEditor({ quizzes: [makeQuiz({ title: 'Algèbre' })] });
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.getByText('Algèbre')).toBeTruthy();
  });

  it('affiche l\'état vide quand aucun quiz', () => {
    renderEditor({ quizzes: [] });
    expect(screen.getByText(listT.empty)).toBeTruthy();
  });

  it('clic sur la croix ferme l\'éditeur', () => {
    const { onClose } = renderEditor();
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('Échap ferme l\'éditeur depuis la liste (rien en cours de saisie)', () => {
    const { onClose } = renderEditor();
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe('QuizEditor — Échap ne fait pas perdre la saisie', () => {
  it('dans le formulaire d\'un quiz, Échap ne ferme pas et la saisie reste', () => {
    const { onClose } = renderEditor({ quizzes: [] });
    fireEvent.click(screen.getByText(listT.create));
    const title = screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement;
    fireEvent.change(title, { target: { value: 'Quiz en cours' } });

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });

    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText(editorT.newQuizTitle)).toBeTruthy();
    expect((screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement).value).toBe(
      'Quiz en cours'
    );
  });

  it('dans l\'éditeur d\'une question, Échap ne ferme pas et l\'énoncé reste', async () => {
    const { onClose } = renderEditor({ quizzes: [makeQuiz({ title: 'Quiz A' })] });
    fireEvent.click(screen.getByLabelText(listT.editAria('Quiz A')));
    fireEvent.click(await screen.findByText(formT.addQuestion));
    fireEvent.change(promptField(), { target: { value: 'Énoncé en cours' } });

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });

    expect(onClose).not.toHaveBeenCalled();
    expect(promptField().value).toBe('Énoncé en cours');
  });
});

describe('QuizEditor — navigation liste → formulaire', () => {
  it('le crayon ouvre le formulaire du quiz', () => {
    renderEditor({ quizzes: [makeQuiz({ title: 'Quiz A' })] });
    fireEvent.click(screen.getByLabelText(listT.editAria('Quiz A')));
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
    // titre pré-rempli
    expect((screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement).value).toBe('Quiz A');
  });

  it('« Créer » ouvre un formulaire de nouveau quiz vide', () => {
    renderEditor({ quizzes: [] });
    fireEvent.click(screen.getByText(listT.create));
    expect(screen.getByText(editorT.newQuizTitle)).toBeTruthy();
    expect((screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement).value).toBe('');
  });

  it('onFetchQuiz est appelé à l\'ouverture et hydrate le formulaire', async () => {
    const onFetchQuiz = vi.fn(async (id: number) =>
      makeQuiz({ id, title: 'Détaillé', questions: [] })
    );
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Quiz A' })], handlers: { onFetchQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Quiz A')));
    await waitFor(() => expect(onFetchQuiz).toHaveBeenCalledWith(1));
    await screen.findByText(editorT.editQuizTitle);
  });

  it('échec de onFetchQuiz : reste sur la liste et affiche un popup d\'erreur', async () => {
    const onFetchQuiz = vi.fn(async () => {
      throw new Error('boom');
    });
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Quiz A' })], handlers: { onFetchQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Quiz A')));
    await screen.findByText(editorT.loadError);
    // toujours en vue liste (pas de titre de formulaire)
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
  });
});

describe('QuizEditor — persistance méta (un seul appel)', () => {
  it('création : onCreateQuiz reçoit le quiz complet ; notifie onQuizzesChange', async () => {
    const onCreateQuiz = vi.fn(async (_courseId: number, quiz: Quiz) => ({
      ...quiz,
      id: 999,
    }));
    const onQuizzesChange = vi.fn();
    renderEditor({ quizzes: [], handlers: { onCreateQuiz }, onQuizzesChange });
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Nouveau' },
    });
    fireEvent.click(screen.getByText(formT.create));
    await waitFor(() => expect(onCreateQuiz).toHaveBeenCalledTimes(1));
    const [courseId, payload] = onCreateQuiz.mock.calls[0];
    expect(courseId).toBe(42);
    expect(payload.title).toBe('Nouveau');
    expect(onQuizzesChange).toHaveBeenCalled();
    // le quiz réconcilié (id serveur 999) est remonté
    const last = onQuizzesChange.mock.calls.at(-1)![0] as Quiz[];
    expect(last.some((q) => q.id === 999)).toBe(true);
  });

  it('édition : onUpdateQuiz reçoit méta + questions en un seul appel', async () => {
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Ancien', isPublished: false })],
      handlers: { onUpdateQuiz },
      onQuizzesChange,
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Ancien')));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Renommé' },
    });
    // bascule « Publié »
    fireEvent.click(screen.getByText(formT.published));
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalledTimes(1));
    const [id, payload] = onUpdateQuiz.mock.calls[0];
    expect(id).toBe(1);
    expect(payload.title).toBe('Renommé');
    expect(payload.isPublished).toBe(true);
  });

  it('estampille orderIndex des questions selon leur position finale', async () => {
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    renderEditor({
      quizzes: [
        makeQuiz({
          id: 1,
          title: 'Q',
          questions: [
            { id: 5, qType: 'true_false', prompt: 'p1', totalScore: 1 },
            { id: 6, qType: 'true_false', prompt: 'p2', totalScore: 1 },
          ],
        }),
      ],
      handlers: { onUpdateQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalled());
    const payload = onUpdateQuiz.mock.calls[0][1] as Quiz;
    expect(payload.questions?.map((q) => q.orderIndex)).toEqual([0, 1]);
  });

  it('échec de sauvegarde : affiche le popup d\'erreur, reste sur le formulaire', async () => {
    const onUpdateQuiz = vi.fn(async () => {
      throw new Error('nope');
    });
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: { onUpdateQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    await screen.findByText(editorT.saveError);
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
  });
});

describe('QuizEditor — refus métier de l’enregistrement', () => {
  it('affiche le message du serveur, qui nomme la question à corriger', async () => {
    const message = 'Question 2 : un harnais dépasse 50000 caractères.';
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: {
        onUpdateQuiz: vi.fn(async () => {
          throw new QuizSaveRejectedError(message);
        }),
      },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    await screen.findByText(message);
    expect(screen.queryByText(editorT.saveError)).toBeNull();
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
  });

  it('quiz trop volumineux (413) : message dédié, pas « Réessayez »', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: {
        onUpdateQuiz: vi.fn(async () => {
          throw new QuizSaveRejectedError('', 'tooLarge');
        }),
      },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    await screen.findByText(editorT.saveTooLarge);
    expect(screen.queryByText(editorT.saveError)).toBeNull();
  });

  it.each([
    ['checkUnavailable', editorT.saveCheckUnavailable],
    ['checkRunning', editorT.saveCheckRunning],
    ['checkBusy', editorT.saveCheckBusy],
  ] as const)('harnais non vérifiés (503 %s de core) : message dédié, saisie conservée', async (reason, text) => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: {
        onUpdateQuiz: vi.fn(async () => {
          throw new QuizSaveRejectedError('', reason);
        }),
      },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    await screen.findByText(text);
    expect(screen.queryByText(editorT.saveError)).toBeNull();
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
  });
});

describe('QuizEditor — annulation défait la session', () => {
  it('Annuler en création retire le quiz temporaire et revient à la liste', () => {
    renderEditor({ quizzes: [] });
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Éphémère' },
    });
    fireEvent.click(screen.getByText(formT.cancel));
    // retour liste, quiz non persisté absent
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.getByText(listT.empty)).toBeTruthy();
  });

  it('Annuler après ajout de question défait l\'ajout', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q', questions: [] })],
      handlers: { onFetchQuestionTypes: () => QUESTION_TYPES },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    // ajoute une question
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    fireEvent.change(promptField(), { target: { value: 'Nouvelle Q' } });
    // true_false valide, on enregistre la question (en mémoire)
    fireEvent.click(screen.getByLabelText(qT.typeLabel, { exact: false }));
    fireEvent.click(screen.getByRole('option', { name: 'Vrai/Faux' }));
    fireEvent.click(screen.getByText(qT.add));
    // de retour au formulaire, la question apparaît
    await screen.findByText(formT.save);
    // Annule tout le formulaire → défait l'ajout
    fireEvent.click(screen.getByText(formT.cancel));
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    // le compte de questions du quiz reste 0
    expect(screen.getByText(listT.questionsCount(0))).toBeTruthy();
  });
});

describe('QuizEditor — navigation question/harnais', () => {
  it('ajouter une question ouvre la vue question', async () => {
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })] });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.addQuestion));
    expect(await screen.findByText(editorT.newQuestionTitle)).toBeTruthy();
  });

  it('éditer une question existante ouvre la vue question pré-remplie', () => {
    renderEditor({
      quizzes: [
        makeQuiz({
          id: 1,
          title: 'Q',
          questions: [{ id: 7, qType: 'true_false', prompt: 'Déjà là', totalScore: 2 }],
        }),
      ],
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByLabelText(formT.editQuestionAria));
    expect(screen.getByText(editorT.editQuestionTitle)).toBeTruthy();
    expect(promptField().value).toBe('Déjà là');
  });

  it('question Code → « Gérer » ouvre la vue harnais ; retour applique les harnais', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: { onFetchQuestionTypes: () => QUESTION_TYPES },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    // passe au type Code
    fireEvent.click(screen.getByLabelText(qT.typeLabel, { exact: false }));
    fireEvent.click(screen.getByRole('option', { name: 'Code' }));
    // Gérer les harnais
    fireEvent.click(screen.getByText(qT.manageHarness));
    expect(await screen.findByText(editorT.harnessTitle)).toBeTruthy();
    // ajoute un harnais et le nomme
    fireEvent.click(screen.getByText(`+ ${hT.add}`));
    fireEvent.change(screen.getByPlaceholderText(hT.namePlaceholder), {
      target: { value: 'Cas 1' },
    });
    fireEvent.click(screen.getByText(hT.save));
    // retour à la vue question ; le compteur de harnais reflète 1
    await screen.findByText(editorT.newQuestionTitle);
    expect(screen.getByText(qT.harnessCount(1))).toBeTruthy();
  });

  it('harnais d\'une question Code Java : « Ajouter » insère le gabarit booléen du langage', async () => {
    // Branchement réel de defaultHarness (QuizEditor → HarnessBody) : l'ancien gabarit Java
    // (« lève une exception ») décrivait une forme que le runner refuse.
    const java = { id: 5, name: 'Java' };
    renderEditor({
      languages: [{ id: 1, name: 'Python' }, java],
      quizzes: [
        makeQuiz({
          id: 1,
          title: 'Q',
          questions: [
            { id: 7, qType: 'coding', prompt: 'Écris doubler', totalScore: 1, language: java, testCases: [] },
          ],
        } as Partial<Quiz>),
      ],
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByLabelText(formT.editQuestionAria));
    fireEvent.click(screen.getByText(qT.manageHarness));
    expect(await screen.findByText(editorT.harnessTitle)).toBeTruthy();
    fireEvent.click(screen.getByText(`+ ${hT.add}`));
    const code = (screen.getByLabelText(hT.codeAria(1)) as HTMLTextAreaElement).value;
    expect(code).toMatch(/renvoie true/);
    expect(code).not.toMatch(/exception/);
  });

  it('chevron retour depuis la question revient au formulaire', async () => {
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })] });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    fireEvent.click(screen.getByLabelText('Retour'));
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
  });
});

// Garde : le formulaire du quiz est démonté pendant l'édition d'une question ; le titre et les
// interrupteurs saisis (non encore enregistrés) doivent survivre au retour.
describe('QuizEditor — méta du quiz conservées pendant l’édition d’une question', () => {
  const titleField = () => screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement;
  const publishedSwitch = () => screen.getByRole('switch', { name: formT.published });

  it('création : titre et « Publié » survivent à l’ajout d’une question', async () => {
    renderEditor({ quizzes: [], handlers: { onFetchQuestionTypes: () => QUESTION_TYPES } });
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(titleField(), { target: { value: 'Titre saisi en premier' } });
    fireEvent.click(publishedSwitch());
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    fireEvent.change(promptField(), { target: { value: 'Une question.' } });
    fireEvent.click(screen.getByLabelText(qT.typeLabel, { exact: false }));
    fireEvent.click(screen.getByRole('option', { name: 'Vrai/Faux' }));
    fireEvent.click(screen.getByText(qT.add));
    await screen.findByText(editorT.newQuizTitle);
    expect(screen.getByText('Une question.')).toBeTruthy();
    expect(titleField().value).toBe('Titre saisi en premier');
    expect(publishedSwitch().getAttribute('aria-checked')).toBe('true');
  });

  it('édition : le chevron retour conserve la saisie ; « Annuler » la défait', async () => {
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q', isPublished: true })] });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.change(titleField(), { target: { value: 'Q renommé' } });
    fireEvent.click(publishedSwitch());
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    // Session modifiée : le chevron demande confirmation avant de quitter la question.
    fireEvent.click(screen.getByLabelText('Retour'));
    expect(screen.getByText(editorT.discardTitle)).toBeTruthy();
    // « Continuer l'édition » : on reste sur la question.
    fireEvent.click(screen.getByText(editorT.discardCancel));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(screen.getByText(editorT.newQuestionTitle)).toBeTruthy();
    // « Quitter sans enregistrer » : retour au formulaire, dont la saisie est conservée.
    fireEvent.click(screen.getByLabelText('Retour'));
    fireEvent.click(screen.getByText(editorT.discardConfirm));
    expect(titleField().value).toBe('Q renommé');
    expect(publishedSwitch().getAttribute('aria-checked')).toBe('false');
    // « Annuler » restaure l'instantané : le titre d'origine revient dans la liste.
    fireEvent.click(screen.getByText(formT.cancel));
    expect(screen.getByLabelText(listT.editAria('Q'))).toBeTruthy();
  });
});

describe('QuizEditor — suppressions via popup de confirmation', () => {
  it('supprimer un quiz : popup de confirmation puis onDeleteQuiz', async () => {
    const onDeleteQuiz = vi.fn(async () => {});
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'À supprimer' })],
      handlers: { onDeleteQuiz },
      onQuizzesChange,
    });
    fireEvent.click(screen.getByLabelText(listT.deleteAria('À supprimer')));
    // popup de confirmation
    expect(screen.getByText(editorT.deleteQuizTitle)).toBeTruthy();
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(onDeleteQuiz).toHaveBeenCalledWith(1));
    // retiré de la liste
    await waitFor(() => expect(screen.queryByText('À supprimer')).toBeNull());
    expect(onQuizzesChange).toHaveBeenCalled();
  });

  it('annuler la confirmation n\'appelle pas onDeleteQuiz', () => {
    const onDeleteQuiz = vi.fn(async () => {});
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Garde-moi' })],
      handlers: { onDeleteQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.deleteAria('Garde-moi')));
    fireEvent.click(screen.getByText('Annuler'));
    expect(onDeleteQuiz).not.toHaveBeenCalled();
    expect(screen.getByText('Garde-moi')).toBeTruthy();
  });

  it('supprimer une question : confirmation puis retrait EN MÉMOIRE (pas d\'appel API)', async () => {
    const onDeleteQuiz = vi.fn(async () => {});
    renderEditor({
      quizzes: [
        makeQuiz({
          id: 1,
          title: 'Q',
          questions: [{ id: 7, qType: 'true_false', prompt: 'À retirer', totalScore: 1 }],
        }),
      ],
      handlers: { onDeleteQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    expect(screen.getByText('À retirer')).toBeTruthy();
    fireEvent.click(screen.getByLabelText(formT.deleteQuestionAria));
    // confirmation « question »
    expect(screen.getByText(editorT.deleteQuestionTitle)).toBeTruthy();
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(screen.queryByText('À retirer')).toBeNull());
    // aucune suppression API pour une question (persistée à l'enregistrement)
    expect(onDeleteQuiz).not.toHaveBeenCalled();
  });
});

describe('QuizEditor — fetch de la liste', () => {
  it('avec onFetchQuizzes, remplace la liste au retour du fetch', async () => {
    const onFetchQuizzes = vi.fn(async () => [
      makeQuiz({ id: 2, title: 'Depuis le serveur' }),
    ]);
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Périmé' })], handlers: { onFetchQuizzes } });
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledWith(42));
    expect(await screen.findByText('Depuis le serveur')).toBeTruthy();
  });

  it('lecture de liste répondue juste après le détail d\'un quiz ouvert : les questions restent', async () => {
    // Revue #246 : l'effet n'annule la lecture qu'au rendu du formulaire ; une réponse arrivée
    // entre le détail et ce rendu remplaçait le quiz complet par sa version sans questions.
    let resolveList!: (q: Quiz[]) => void;
    const onFetchQuizzes = vi
      .fn()
      .mockResolvedValueOnce([makeQuiz()])
      .mockImplementationOnce(() => new Promise<Quiz[]>((res) => (resolveList = res)))
      .mockResolvedValue([makeQuiz()]);
    let resolveFull!: (q: Quiz) => void;
    const detail = new Promise<Quiz>((res) => (resolveFull = res));
    const onFetchQuiz = vi.fn(() => detail);
    const { rerender } = renderEditor({ handlers: { onFetchQuizzes, onFetchQuiz } });
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(1));
    // Seconde lecture de la liste (passage au cours 43), laissée en vol.
    rerender(<QuizEditor courseId={43} quizzes={[makeQuiz()]} onClose={vi.fn()}
      handlers={{ onFetchQuizzes, onFetchQuiz }} />);
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(2));
    fireEvent.click(await screen.findByLabelText(listT.editAria('Quiz A')));
    expect(onFetchQuiz).toHaveBeenCalledTimes(1);
    // openEdit attend `detail` depuis le clic : cette réaction, enregistrée APRÈS la sienne sur la
    // même promesse, court juste après sa suite (invalidation, détail inséré, formulaire demandé).
    // Dans `act`, aucun rendu entre les deux : l'effet n'a pas encore pu annuler la lecture.
    const listAnswered = detail.then(() => resolveList([makeQuiz()]));
    await act(async () => {
      resolveFull(makeQuiz({
        questions: [{ id: 7, qType: 'true_false', prompt: 'Question gardée', totalScore: 1 }],
      } as Partial<Quiz>));
      await listAnswered;
    });
    expect(await screen.findByText('Question gardée')).toBeTruthy();
  });
});

describe('QuizEditor — réordonnancement (échec de persistance)', () => {
  // jsdom n'implémente pas elementFromPoint : on le stubbe pour cibler une rangée.
  function setElementFromPoint(el: Element | null) {
    (
      document as unknown as { elementFromPoint: (x: number, y: number) => Element | null }
    ).elementFromPoint = () => el;
  }

  it('un échec (ex. 403) ANNULE le réordre optimiste et remonte un popup', async () => {
    // onReorderQuizzes rejette → simule un 403 (pas les droits) côté serveur.
    const onReorderQuizzes = vi.fn().mockRejectedValue(new Error('403'));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Quiz A' }), makeQuiz({ id: 2, title: 'Quiz B' })],
      handlers: { onReorderQuizzes },
      onQuizzesChange,
    });

    // Les rangées sont rendues dans un Portal (EditorShell) → on requête le document entier.
    const rowA = document.querySelector('[data-reorder-id="1"]') as HTMLElement;
    const rowB = document.querySelector('[data-reorder-id="2"]') as HTMLElement;
    const gripA = rowA.querySelector('span') as HTMLElement; // 1re <span> = poignée (⋮⋮)
    (gripA as unknown as { setPointerCapture: () => void }).setPointerCapture = () => {};

    // Glisse Quiz A au-dessus de Quiz B, puis relâche → commit du nouvel ordre [2, 1].
    fireEvent.pointerDown(gripA, { button: 0, pointerType: 'mouse', pointerId: 1 });
    setElementFromPoint(rowB);
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pointermove'), { clientX: 0, clientY: 30 }));
    });
    act(() => {
      window.dispatchEvent(new Event('pointerup'));
    });
    // « click » envoyé par le navigateur au relâchement : le hook l'avale après un vrai glissé.
    // Sans lui, l'écouteur resterait armé et avalerait le premier clic du test suivant.
    fireEvent.click(gripA);

    // La persistance a été tentée avec le nouvel ordre…
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    // …puis a échoué → popup d'erreur affiché.
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    // …et l'ordre a été REVERTÉ (dernier commit vers la sidebar = ordre initial [1, 2]).
    const lastCommit = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(lastCommit.map((q) => q.id)).toEqual([1, 2]);
    // …et la liste affichée aussi.
    const ids = [...document.querySelectorAll('[data-reorder-id]')].map((el) =>
      el.getAttribute('data-reorder-id')
    );
    expect(ids).toEqual(['1', '2']);
  });
});

// Confirmation de perte de données (garde de fermeture) : la croix et le voile demandent
// confirmation dès que la session d'édition contient une modification non enregistrée.
describe('QuizEditor — fermeture avec des modifications non enregistrées', () => {
  const titleField = () => screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement;
  const overlay = () => screen.getByRole('dialog').parentElement as HTMLElement;

  async function openForm(onClose?: () => void) {
    const utils = renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })], ...(onClose ? { onClose } : {}) });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    await screen.findByPlaceholderText(formT.titlePlaceholder);
    return utils;
  }

  it('sans modification : la croix ferme directement, sans confirmation', async () => {
    const { onClose } = await openForm();
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('titre modifié : la croix demande confirmation ; « Continuer l’édition » garde la saisie', async () => {
    const { onClose } = await openForm();
    fireEvent.change(titleField(), { target: { value: 'Q modifié' } });
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.getByText(editorT.discardTitle)).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText(editorT.discardCancel));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(titleField().value).toBe('Q modifié');
    expect(onClose).not.toHaveBeenCalled();
  });

  it('« Quitter sans enregistrer » ferme vraiment l’éditeur', async () => {
    const { onClose } = await openForm();
    fireEvent.click(screen.getByRole('switch', { name: formT.daily }));
    fireEvent.click(screen.getByLabelText('Fermer'));
    fireEvent.click(screen.getByText(editorT.discardConfirm));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('un clic sur le voile passe aussi par la confirmation', async () => {
    const { onClose } = await openForm();
    fireEvent.click(screen.getByRole('switch', { name: formT.allowRetry }));
    fireEvent.mouseDown(overlay());
    fireEvent.click(overlay());
    expect(screen.getByText(editorT.discardTitle)).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('sans modification : le chevron revient à la liste sans confirmation', async () => {
    await openForm();
    fireEvent.click(screen.getByLabelText('Retour'));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
  });

  it('après « Annuler », la session n’est plus modifiée : la croix ferme directement', async () => {
    const { onClose } = await openForm();
    fireEvent.change(titleField(), { target: { value: 'Q modifié' } });
    fireEvent.click(screen.getByText(formT.cancel));
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

// Parcours relevés par Stryker (#117) : chacun correspond à un comportement que les tests ne
// vérifiaient pas (chargement, nouvel essai, état « modifié », questions éditées en place…).
describe('QuizEditor — parcours complémentaires', () => {
  const titleField = () => screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement;

  async function addTrueFalse(prompt: string) {
    fireEvent.click(screen.getByText(formT.addQuestion));
    await screen.findByText(editorT.newQuestionTitle);
    fireEvent.change(promptField(), { target: { value: prompt } });
    fireEvent.click(screen.getByLabelText(qT.typeLabel, { exact: false }));
    fireEvent.click(screen.getByRole('option', { name: 'Vrai/Faux' }));
  }

  it('liste : indicateur de chargement tant que le serveur n’a pas répondu', async () => {
    let resolve!: (quizzes: Quiz[]) => void;
    const onFetchQuizzes = vi.fn(() => new Promise<Quiz[]>((res) => (resolve = res)));
    renderEditor({ quizzes: [], handlers: { onFetchQuizzes } });
    expect(screen.getByText(listT.loading)).toBeTruthy();
    expect(screen.queryByText(listT.empty)).toBeNull();
    await act(async () => resolve([makeQuiz({ id: 3, title: 'Chargé' })]));
    expect(screen.queryByText(listT.loading)).toBeNull();
    expect(screen.getByText('Chargé')).toBeTruthy();
  });

  it('ouverture en échec : « Réessayer » relance le chargement et ouvre le formulaire', async () => {
    const onFetchQuiz = vi
      .fn()
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce(makeQuiz({ id: 1, title: 'Quiz A' }));
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Quiz A' })], handlers: { onFetchQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Quiz A')));
    await screen.findByText(editorT.loadError);
    fireEvent.click(screen.getByRole('button', { name: 'Réessayer' }));
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    expect(onFetchQuiz).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(editorT.loadError)).toBeNull();
  });

  it('après un enregistrement réussi, la session n’est plus modifiée : la croix ferme directement', async () => {
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    const { onClose } = renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q' })],
      handlers: { onUpdateQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.change(titleField(), { target: { value: 'Q renommé' } });
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalled());
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('supprimer une question rend la session modifiée : la croix demande confirmation', async () => {
    const { onClose } = renderEditor({
      quizzes: [
        makeQuiz({ id: 1, title: 'Q', questions: [{ id: 7, qType: 'true_false', prompt: 'X', totalScore: 1 }] }),
      ],
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByLabelText(formT.deleteQuestionAria));
    expect(screen.getByText(editorT.deleteQuestionBody)).toBeTruthy(); // texte propre aux questions
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(screen.queryByText(editorT.deleteQuestionTitle)).toBeNull());
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.getByText(editorT.discardTitle)).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('supprimer un quiz : la confirmation porte le texte propre aux quiz', () => {
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })] });
    fireEvent.click(screen.getByLabelText(listT.deleteAria('Q')));
    expect(screen.getByText(editorT.deleteQuizBody)).toBeTruthy();
    expect(screen.queryByText(editorT.deleteQuestionBody)).toBeNull();
  });

  it('modifier une question existante la remplace en place (pas de doublon)', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q', questions: [] })],
      handlers: { onFetchQuestionTypes: () => QUESTION_TYPES },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    await addTrueFalse('Première version');
    fireEvent.click(screen.getByText(qT.add));
    await screen.findByText('Première version');
    fireEvent.click(screen.getByLabelText(formT.editQuestionAria));
    await screen.findByText(editorT.editQuestionTitle);
    fireEvent.change(promptField(), { target: { value: 'Version corrigée' } });
    fireEvent.click(screen.getByText(qT.save));
    await screen.findByText('Version corrigée');
    expect(screen.queryByText('Première version')).toBeNull();
    expect(screen.getAllByLabelText(formT.editQuestionAria)).toHaveLength(1);
  });

  it('sous-titre de l’éditeur de question : position dans le quiz (« Question n »)', async () => {
    renderEditor({
      quizzes: [
        makeQuiz({
          id: 1,
          title: 'Q',
          questions: [
            { id: 7, qType: 'true_false', prompt: 'Un', totalScore: 1 },
            { id: 8, qType: 'true_false', prompt: 'Deux', totalScore: 1 },
          ],
        }),
      ],
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getAllByLabelText(formT.editQuestionAria)[1]);
    expect(await screen.findByText(editorT.questionSubtitle(2))).toBeTruthy();
    fireEvent.click(screen.getByLabelText('Retour')); // rien de modifié : retour direct
    fireEvent.click(screen.getByText(formT.addQuestion));
    expect(await screen.findByText(editorT.questionSubtitle(3))).toBeTruthy();
  });

  it('retour depuis la vue « Tester » : aucune confirmation, on revient à la question', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q', questions: [] })],
      handlers: { onFetchQuestionTypes: () => QUESTION_TYPES },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    await addTrueFalse('À tester'); // session modifiée
    fireEvent.click(screen.getByText(qT.test));
    await screen.findByText(editorT.testTitle);
    fireEvent.click(screen.getByLabelText('Retour'));
    expect(screen.queryByText(editorT.discardTitle)).toBeNull();
    expect(await screen.findByText(editorT.newQuestionTitle)).toBeTruthy();
    expect(promptField().value).toBe('À tester');
  });
});

// Deuxième passe Stryker (#117) : parcours encore non vérifiés (réordonnancements réussis,
// création puis modification, indicateurs d'attente, identifiants temporaires).
describe('QuizEditor — parcours complémentaires (2)', () => {
  function setElementFromPoint(el: Element | null) {
    (
      document as unknown as { elementFromPoint: (x: number, y: number) => Element | null }
    ).elementFromPoint = () => el;
  }

  /** Saisit la rangée `from` (par sa poignée) et la glisse sur la rangée `over`, sans relâcher. */
  function startDrag(from: string, over: string): HTMLElement {
    const src = document.querySelector(`[data-reorder-id="${from}"]`) as HTMLElement;
    const dst = document.querySelector(`[data-reorder-id="${over}"]`) as HTMLElement;
    const grip = src.querySelector('span') as HTMLElement;
    (grip as unknown as { setPointerCapture: () => void }).setPointerCapture = () => {};
    fireEvent.pointerDown(grip, { button: 0, pointerType: 'mouse', pointerId: 1 });
    setElementFromPoint(dst);
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pointermove'), { clientX: 0, clientY: 30 }));
    });
    return grip;
  }

  /** Glisse la rangée `from` (par sa poignée) sur la rangée `over`, puis relâche. */
  function dragRow(from: string, over: string) {
    const grip = startDrag(from, over);
    act(() => {
      window.dispatchEvent(new Event('pointerup'));
    });
    fireEvent.click(grip); // clic de fin de geste, avalé par le hook
  }

  const twoQuestions = () =>
    makeQuiz({
      id: 1,
      title: 'Q',
      questions: [
        { id: 7, qType: 'true_false', prompt: 'Première', totalScore: 1 },
        { id: 8, qType: 'true_false', prompt: 'Seconde', totalScore: 1 },
      ],
    });

  it('réordonner les questions du formulaire : nouvel ordre enregistré, session modifiée', async () => {
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    const { onClose } = renderEditor({ quizzes: [twoQuestions()], handlers: { onUpdateQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    dragRow('8', '7');
    // Session modifiée : la croix demande confirmation.
    fireEvent.click(screen.getByLabelText('Fermer'));
    expect(screen.getByText(editorT.discardTitle)).toBeTruthy();
    fireEvent.click(screen.getByText(editorT.discardCancel));
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalled());
    const payload = onUpdateQuiz.mock.calls[0][1];
    expect(payload.questions!.map((q) => q.id)).toEqual([8, 7]);
  });

  it('réordonner les quiz (succès) : persisté avec le nouvel ordre et remonté à la barre latérale', async () => {
    const onReorderQuizzes = vi.fn(async () => {});
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Quiz A' }), makeQuiz({ id: 2, title: 'Quiz B' })],
      handlers: { onReorderQuizzes },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    const last = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(last.map((q) => q.id)).toEqual([2, 1]);
    expect(screen.queryByText(editorT.reorderError)).toBeNull();
  });

  it('réordonner les quiz sans persistance (mode mémoire) : ordre local seulement', () => {
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Quiz A' }), makeQuiz({ id: 2, title: 'Quiz B' })],
      onQuizzesChange,
    });
    dragRow('2', '1');
    const last = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(last.map((q) => q.id)).toEqual([2, 1]);
  });

  it('créer : retour à la liste ; rouvrir le quiz puis enregistrer met à jour (pas de 2e création)', async () => {
    const onCreateQuiz = vi.fn(async (_c: number, quiz: Quiz) => ({ ...quiz, id: 999 }));
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    renderEditor({ quizzes: [], handlers: { onCreateQuiz, onUpdateQuiz } });
    fireEvent.click(screen.getByText(listT.create));
    // Quiz neuf : rien de coché par défaut.
    expect(screen.getByRole('switch', { name: formT.daily }).getAttribute('aria-checked')).toBe('false');
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), { target: { value: 'Nouveau' } });
    fireEvent.click(screen.getByText(formT.create));
    // Enregistré : l'éditeur remonte d'un cran, à la liste, qui montre le quiz créé (#201).
    expect(await screen.findByText(editorT.listTitle)).toBeTruthy();
    fireEvent.click(screen.getByLabelText(listT.editAria('Nouveau')));
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() =>
      expect(onUpdateQuiz).toHaveBeenCalledWith(999, expect.objectContaining({ title: 'Nouveau' }))
    );
    expect(onCreateQuiz).toHaveBeenCalledTimes(1);
  });

  it('créer sans persistance (mode mémoire) : retour à la liste, le quiz se rouvre en modification', async () => {
    renderEditor({ quizzes: [] });
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), { target: { value: 'Local' } });
    fireEvent.click(screen.getByText(formT.create));
    expect(await screen.findByText(editorT.listTitle)).toBeTruthy();
    fireEvent.click(screen.getByLabelText(listT.editAria('Local')));
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    expect(screen.queryByText(formT.create)).toBeNull();
  });

  it('modifier puis enregistrer : retour à la liste, qui montre le quiz à jour', async () => {
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })], handlers: { onUpdateQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), { target: { value: 'Q renommé' } });
    fireEvent.click(screen.getByText(formT.save));
    expect(await screen.findByText(editorT.listTitle)).toBeTruthy();
    expect(screen.getByText('Q renommé')).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
  });

  it('pendant l’enregistrement, le bouton est désactivé ; il revient après la réponse', async () => {
    let resolve!: () => void;
    const onUpdateQuiz = vi.fn(() => new Promise<void>((res) => (resolve = res)));
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })], handlers: { onUpdateQuiz } });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    fireEvent.click(screen.getByText(formT.save));
    const lastButton = () => screen.getAllByRole('button').at(-1) as HTMLButtonElement;
    await waitFor(() => expect(lastButton().disabled).toBe(true));
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy(); // pas de retour avant la réponse
    await act(async () => resolve());
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
  });

  it('ouverture en cours : le crayon du quiz est marqué occupé jusqu’à la réponse', async () => {
    let resolve!: (q: Quiz) => void;
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolve = res)));
    renderEditor({ quizzes: [makeQuiz({ id: 1, title: 'Q' })], handlers: { onFetchQuiz } });
    const pencil = screen.getByLabelText(listT.editAria('Q'));
    fireEvent.click(pencil);
    expect(pencil.getAttribute('aria-busy')).toBe('true');
    await act(async () => resolve(makeQuiz({ id: 1, title: 'Q' })));
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
  });

  it('détail arrivé après un autre choix (pastille « à revoir ») : la vue choisie reste affichée', async () => {
    // Revue #246 : crayon de A (réseau lent), puis pastille de B ; la réponse de A remplaçait
    // la vue « à revoir » de B par le formulaire de A.
    let resolve!: (q: Quiz) => void;
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolve = res)));
    renderEditor({
      quizzes: [
        makeQuiz({ id: 1, title: 'A' }),
        makeQuiz({ id: 2, title: 'B', reviewAttemptCount: 1 }),
      ],
      handlers: {
        onFetchQuiz,
        onFetchReviewAttempts: vi.fn(async () => []),
        onRegradeAttempt: vi.fn(),
      },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.reviewAria('B', 1)));
    expect(await screen.findByText(editorT.reviewTitle)).toBeTruthy();
    await act(async () => resolve(makeQuiz({ id: 1, title: 'A' })));
    expect(screen.getByText(editorT.reviewTitle)).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
  });

  it('crayon → pastille → retour → réponse du détail : crayon libre, liste relue appliquée, rien ne s’ouvre', async () => {
    // Revue #246 : l'ouverture abandonnée gardait son spinner (crayon désactivé) jusqu'à la
    // réponse du détail, qui invalidait alors la lecture de liste lancée par le retour.
    let resolveFull!: (q: Quiz) => void;
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolveFull = res)));
    let resolveList!: (q: Quiz[]) => void;
    const quizzes = [
      makeQuiz({ id: 1, title: 'A' }),
      makeQuiz({ id: 2, title: 'B', reviewAttemptCount: 1 }),
    ];
    const onFetchQuizzes = vi
      .fn()
      .mockResolvedValueOnce(quizzes)
      .mockImplementationOnce(() => new Promise<Quiz[]>((res) => (resolveList = res)));
    renderEditor({
      quizzes,
      handlers: {
        onFetchQuizzes,
        onFetchQuiz,
        onFetchReviewAttempts: vi.fn(async () => []),
        onRegradeAttempt: vi.fn(),
      },
    });
    fireEvent.click(await screen.findByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.reviewAria('B', 1)));
    expect(await screen.findByText(editorT.reviewTitle)).toBeTruthy();
    fireEvent.click(screen.getByLabelText(/retour/i));
    expect(await screen.findByText(editorT.listTitle)).toBeTruthy();
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(2));
    // Crayon de A utilisable dès le retour : plus de spinner de l'ouverture abandonnée.
    const pencilA = screen.getByLabelText(listT.editAria('A')) as HTMLButtonElement;
    expect(pencilA.getAttribute('aria-busy')).toBe('false');
    expect(pencilA.disabled).toBe(false);
    // Le détail de A arrive, puis la lecture de liste du retour : celle-ci s'applique.
    await act(async () => resolveFull(makeQuiz({ id: 1, title: 'A' })));
    await act(async () => resolveList([makeQuiz({ id: 1, title: 'A relu' })]));
    expect(await screen.findByText('A relu')).toBeTruthy();
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
  });

  it('relance puis retour pendant une ouverture abandonnée : la pastille est recalée', async () => {
    // Revue #246 : la relecture demandée par markRegraded était invalidée par le détail du quiz
    // dont l'ouverture avait été abandonnée ; la pastille gardait un « à revoir » de trop.
    const eva: ReviewAttempt = {
      attemptId: 81,
      attemptNo: 2,
      studentName: 'Éva Test',
      submittedAt: '2026-09-02T08:30:00Z',
      noVerdictFailures: 3,
    };
    let resolveFull!: (q: Quiz) => void;
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolveFull = res)));
    let resolveRegrade!: () => void;
    const onRegradeAttempt = vi.fn(
      () => new Promise<void>((resolve) => { resolveRegrade = resolve; })
    );
    let resolveReload!: (q: Quiz[]) => void;
    const onFetchQuizzes = vi
      .fn()
      .mockResolvedValueOnce([makeQuiz({ reviewAttemptCount: 2 })])
      .mockResolvedValueOnce([makeQuiz({ reviewAttemptCount: 2 })])
      .mockImplementationOnce(() => new Promise<Quiz[]>((res) => (resolveReload = res)));
    renderEditor({
      quizzes: [makeQuiz({ reviewAttemptCount: 2 })],
      handlers: {
        onFetchQuizzes,
        onFetchQuiz,
        onFetchReviewAttempts: vi.fn(async () => [eva]),
        onRegradeAttempt,
      },
    });
    fireEvent.click(await screen.findByLabelText(listT.editAria('Quiz A')));
    fireEvent.click(screen.getByLabelText(listT.reviewAria('Quiz A', 2)));
    fireEvent.click(await screen.findByLabelText(reviewT.regradeAria('Éva Test', 2)));
    fireEvent.click(screen.getByLabelText(/retour/i));
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(listT.reviewBadge(2))).toBeTruthy();
    // Relance acceptée : relecture demandée (laissée en vol), puis le détail abandonné arrive.
    await act(async () => resolveRegrade());
    await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(3));
    await act(async () => resolveFull(makeQuiz()));
    await act(async () => resolveReload([makeQuiz({ reviewAttemptCount: 1 })]));
    expect(await screen.findByText(listT.reviewBadge(1))).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
  });

  it('deux crayons de suite : seule la DERNIÈRE ouverture navigue, et son spinner reste', async () => {
    const resolvers = new Map<number, (q: Quiz) => void>();
    const onFetchQuiz = vi.fn((id: number) => new Promise<Quiz>((res) => resolvers.set(id, res)));
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onFetchQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.editAria('B')));
    // A répond en premier : pas de navigation, et le crayon de B reste occupé.
    await act(async () => resolvers.get(1)!(makeQuiz({ id: 1, title: 'A' })));
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.getByLabelText(listT.editAria('B')).getAttribute('aria-busy')).toBe('true');
    await act(async () => resolvers.get(2)!(makeQuiz({ id: 2, title: 'B' })));
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    expect(screen.getByDisplayValue('B')).toBeTruthy();
    expect(screen.queryByDisplayValue('A')).toBeNull();
  });

  it('échec du détail après un autre choix : pas de popup d’erreur sur la vue choisie', async () => {
    let reject!: (e: Error) => void;
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((_res, rej) => (reject = rej)));
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' })],
      handlers: { onFetchQuiz },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByText(listT.create));
    expect(await screen.findByText(editorT.newQuizTitle)).toBeTruthy();
    await act(async () => reject(new Error('503')));
    expect(screen.getByText(editorT.newQuizTitle)).toBeTruthy();
    expect(screen.queryByText(editorT.loadError)).toBeNull();
  });

  /** Quiz A et B ; le détail de A (crayon) reste en vol jusqu'à `resolveDetail`. */
  function renderWithSlowDetail(extra: Partial<React.ComponentProps<typeof QuizEditor>['handlers']> = {}) {
    const resolvers: ((q: Quiz) => void)[] = [];
    const onFetchQuiz = vi.fn(() => new Promise<Quiz>((res) => resolvers.push(res)));
    const onDeleteQuiz = vi.fn(async () => {});
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onFetchQuiz, onDeleteQuiz, ...extra },
      onQuizzesChange,
    });
    const detailA = makeQuiz({
      id: 1,
      title: 'A',
      questions: [{ id: 7, qType: 'true_false', prompt: 'Énoncé de A', totalScore: 1 }],
    });
    const resolveDetail = (i = 0) => act(async () => resolvers[i](detailA));
    // Hors `act` : pour faire répondre le détail et une autre suite dans le même lot.
    const answerDetail = (i = 0) => resolvers[i](detailA);
    return { onFetchQuiz, onDeleteQuiz, onQuizzesChange, resolveDetail, answerDetail };
  }

  it('crayon puis corbeille du même quiz, détail arrivé pendant la confirmation : rien ne s’ouvre derrière', async () => {
    // Revue #246 : le détail ouvrait le formulaire de A derrière la confirmation ; après la
    // suppression, coquille « Modifier le quiz » vide, et le chevron (« Annuler ») ressuscitait A.
    const { onDeleteQuiz, onQuizzesChange, resolveDetail } = renderWithSlowDetail();
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.deleteAria('A')));
    expect(screen.getByText(editorT.deleteQuizTitle)).toBeTruthy();
    await resolveDetail();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(onDeleteQuiz).toHaveBeenCalledWith(1));
    await waitFor(() => expect(screen.queryByText('A')).toBeNull());
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
    expect(screen.queryByLabelText(/retour/i)).toBeNull();
    const lastCommit = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(lastCommit.map((q) => q.id)).toEqual([2]);
  });

  it('crayon puis suppression confirmée, détail arrivé après : le quiz supprimé ne revient pas', async () => {
    // Revue #246 : le détail réinsérait A dans la liste et ouvrait son formulaire (d'où un
    // « Enregistrer » sur un quiz supprimé). On vérifie que ni A ni son formulaire ne reviennent.
    const { onDeleteQuiz, resolveDetail } = renderWithSlowDetail();
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.deleteAria('A')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(onDeleteQuiz).toHaveBeenCalledWith(1));
    await waitFor(() => expect(screen.queryByText('A')).toBeNull());
    await resolveDetail();
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
    expect(screen.queryByText('A')).toBeNull();
    expect(screen.getByText('B')).toBeTruthy();
    // Aucun formulaire ouvert : pas de bouton « Enregistrer » à cliquer.
    expect(screen.queryByText(formT.save)).toBeNull();
  });

  it('confirmation de suppression annulée : le crayon est libre et rouvre le quiz', async () => {
    const { onFetchQuiz, onDeleteQuiz, resolveDetail } = renderWithSlowDetail();
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.click(screen.getByLabelText(listT.deleteAria('A')));
    fireEvent.click(screen.getByText('Annuler'));
    expect(onDeleteQuiz).not.toHaveBeenCalled();
    const pencilA = screen.getByLabelText(listT.editAria('A')) as HTMLButtonElement;
    expect(pencilA.getAttribute('aria-busy')).toBe('false');
    expect(pencilA.disabled).toBe(false);
    // L'ouverture abandonnée répond : elle n'ouvre rien.
    await resolveDetail(0);
    expect(screen.queryByText(editorT.editQuizTitle)).toBeNull();
    // Nouveau clic : nouvelle ouverture, qui navigue.
    fireEvent.click(pencilA);
    expect(onFetchQuiz).toHaveBeenCalledTimes(2);
    await resolveDetail(1);
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    expect(screen.getByText('Énoncé de A')).toBeTruthy();
  });

  it('réordre pendant l’ouverture d’un quiz : « Annuler » du formulaire garde le nouvel ordre', async () => {
    // L'instantané « Annuler » était pris au clic sur le crayon : il défaisait localement un
    // réordre fait pendant le chargement du détail (déjà persisté et remonté à la sidebar).
    const onReorderQuizzes = vi.fn(async () => {});
    const { resolveDetail } = renderWithSlowDetail({ onReorderQuizzes });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    dragRow('1', '2');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    await resolveDetail();
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    fireEvent.click(screen.getByText(formT.cancel));
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    const ids = [...document.querySelectorAll('[data-reorder-id]')].map((el) =>
      el.getAttribute('data-reorder-id')
    );
    expect(ids).toEqual(['2', '1']);
  });

  /**
   * Crayon de A (détail en vol), réordre [2, 1] (PATCH en vol), détail arrivé (formulaire de A
   * avec sa question), puis PATCH refusé. Revue #246 : le retour arrière remettait la liste
   * capturée au réordre (méta seulement) et effaçait les questions du quiz ouvert.
   */
  async function openThenRejectReorder(onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz)) {
    let rejectReorder: (e: Error) => void = () => {};
    const onReorderQuizzes = vi.fn(
      () => new Promise<void>((_res, rej) => (rejectReorder = rej))
    );
    const utils = renderWithSlowDetail({ onReorderQuizzes, onUpdateQuiz });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    dragRow('1', '2');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    await utils.resolveDetail();
    expect(await screen.findByText(editorT.editQuizTitle)).toBeTruthy();
    expect(screen.getByText('Énoncé de A')).toBeTruthy();
    await act(async () => rejectReorder(new Error('403')));
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    return { ...utils, onUpdateQuiz };
  }

  it('réordre refusé après l’arrivée du détail : le formulaire garde ses questions et les enregistre', async () => {
    const { onUpdateQuiz, onQuizzesChange } = await openThenRejectReorder();
    expect(screen.getByText('Énoncé de A')).toBeTruthy();
    // Sidebar : ordre initial, sans la copie de travail du formulaire.
    const lastCommit = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(lastCommit.map((q) => q.id)).toEqual([1, 2]);
    expect(lastCommit[0].questions ?? []).toEqual([]);
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalled());
    expect(onUpdateQuiz.mock.calls[0][1].questions!.map((q) => q.id)).toEqual([7]);
  });

  it('réordre refusé après l’arrivée du détail : « Annuler » rend l’ordre initial', async () => {
    await openThenRejectReorder();
    fireEvent.click(screen.getByText(formT.cancel));
    expect(screen.getByText(editorT.listTitle)).toBeTruthy();
    const ids = [...document.querySelectorAll('[data-reorder-id]')].map((el) =>
      el.getAttribute('data-reorder-id')
    );
    expect(ids).toEqual(['1', '2']);
  });

  it('détail en échec, suppression puis réordre refusé : la sidebar ne reçoit pas le quiz supprimé', async () => {
    // L'instantané « Annuler » pris au clic restait en place après un détail en échec ; le retour
    // arrière d'un réordre refusé le remontait à la sidebar, quiz supprimé depuis compris.
    const onReorderQuizzes = vi.fn().mockRejectedValue(new Error('403'));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [
        makeQuiz({ id: 1, title: 'A' }),
        makeQuiz({ id: 2, title: 'B' }),
        makeQuiz({ id: 3, title: 'C' }),
      ],
      handlers: {
        onFetchQuiz: vi.fn().mockRejectedValue(new Error('503')),
        onDeleteQuiz: vi.fn(async () => {}),
        onReorderQuizzes,
      },
      onQuizzesChange,
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    expect(await screen.findByText(editorT.loadError)).toBeTruthy();
    fireEvent.click(screen.getByLabelText(listT.deleteAria('B')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(screen.queryByText('B')).toBeNull());
    dragRow('3', '1');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [3, 1]));
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    const lastCommit = onQuizzesChange.mock.calls.at(-1)?.[0] as Quiz[];
    expect(lastCommit.map((q) => q.id)).toEqual([1, 3]);
  });

  it('deux nouvelles questions reçoivent des identifiants distincts (aucune n’écrase l’autre)', async () => {
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'Q', questions: [] })],
      handlers: { onFetchQuestionTypes: () => QUESTION_TYPES },
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('Q')));
    for (const prompt of ['Alpha', 'Bêta']) {
      fireEvent.click(screen.getByText(formT.addQuestion));
      await screen.findByText(editorT.newQuestionTitle);
      fireEvent.change(promptField(), { target: { value: prompt } });
      fireEvent.click(screen.getByLabelText(qT.typeLabel, { exact: false }));
      fireEvent.click(screen.getByRole('option', { name: 'Vrai/Faux' }));
      fireEvent.click(screen.getByText(qT.add));
      await screen.findByText(prompt);
    }
    expect(screen.getByText('Alpha')).toBeTruthy();
    expect(screen.getByText('Bêta')).toBeTruthy();
    const ids = [...document.querySelectorAll('[data-reorder-id]')].map((el) =>
      el.getAttribute('data-reorder-id')
    );
    expect(new Set(ids).size).toBe(2);
    // Identifiants temporaires (négatifs) tant que les questions ne sont pas enregistrées.
    expect(ids.every((id) => Number(id) < 0)).toBe(true);
  });

  // ─── Réordre refusé pendant un autre appel, réordres qui se chevauchent (revue #246) ───

  /** PATCH de réordre pilotés à la main : chaque appel reste en vol jusqu'à resolve/reject. */
  function deferredReorder() {
    const calls: { resolve: () => void; reject: (e: Error) => void }[] = [];
    const onReorderQuizzes = vi.fn(
      () => new Promise<void>((resolve, reject) => calls.push({ resolve, reject }))
    );
    return {
      onReorderQuizzes,
      resolve: (i: number) => act(async () => calls[i].resolve()),
      reject: (i: number) => act(async () => calls[i].reject(new Error('403'))),
      // Hors `act` : pour faire répondre ce PATCH et une autre suite dans le même lot.
      rejectInBatch: (i: number) => calls[i].reject(new Error('403')),
    };
  }
  const shownIds = () =>
    [...document.querySelectorAll('[data-reorder-id]')].map((el) => el.getAttribute('data-reorder-id'));
  const lastSidebar = (fn: ReturnType<typeof vi.fn>) =>
    (fn.mock.calls.at(-1)?.[0] as Quiz[]).map((q) => q.id);
  const quizzesABC = () => [
    makeQuiz({ id: 1, title: 'A' }),
    makeQuiz({ id: 2, title: 'B' }),
    makeQuiz({ id: 3, title: 'C' }),
  ];

  it('réordre refusé pendant la création d’un quiz : le quiz créé suit l’ordre rétabli', async () => {
    const reorder = deferredReorder();
    let resolveCreate!: (q: Quiz) => void;
    const onCreateQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolveCreate = res)));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes, onCreateQuiz },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Nouveau' },
    });
    fireEvent.click(screen.getByText(formT.create));
    await waitFor(() => expect(onCreateQuiz).toHaveBeenCalledTimes(1));
    await reorder.reject(0);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    await act(async () => resolveCreate(makeQuiz({ id: 99, title: 'Nouveau' })));
    expect(shownIds()).toEqual(['1', '2', '99']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 2, 99]);
  });

  it('réordre refusé puis création répondue sans rendu entre les deux : l’ordre rétabli reste', async () => {
    // Les deux réponses arrivent avant le moindre rendu (même `act`) : la création doit lire la
    // liste rétablie par le refus, pas celle du dernier rendu (ordre refusé).
    let rejectReorder!: (e: Error) => void;
    const onReorderQuizzes = vi.fn(() => new Promise<void>((_res, rej) => (rejectReorder = rej)));
    let resolveCreate!: (q: Quiz) => void;
    const onCreateQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolveCreate = res)));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes, onCreateQuiz },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Nouveau' },
    });
    fireEvent.click(screen.getByText(formT.create));
    await waitFor(() => expect(onCreateQuiz).toHaveBeenCalledTimes(1));
    await act(async () => {
      rejectReorder(new Error('403'));
      await new Promise((r) => setTimeout(r, 0));
      resolveCreate(makeQuiz({ id: 99, title: 'Nouveau' }));
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(shownIds()).toEqual(['1', '2', '99']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 2, 99]);
  });

  it('réordre refusé pendant l’enregistrement d’un quiz : l’ordre rétabli reste', async () => {
    const reorder = deferredReorder();
    let resolveUpdate!: (q: Quiz) => void;
    const onUpdateQuiz = vi.fn(() => new Promise<Quiz>((res) => (resolveUpdate = res)));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes, onUpdateQuiz },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'A2' },
    });
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalledTimes(1));
    await reorder.reject(0);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    await act(async () => resolveUpdate(makeQuiz({ id: 1, title: 'A2' })));
    expect(shownIds()).toEqual(['1', '2']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 2]);
    expect((onQuizzesChange.mock.calls.at(-1)![0] as Quiz[])[0].title).toBe('A2');
  });

  it('réordre refusé pendant la suppression d’un quiz : l’ordre rétabli reste', async () => {
    const reorder = deferredReorder();
    let resolveDelete!: () => void;
    const onDeleteQuiz = vi.fn(() => new Promise<void>((res) => (resolveDelete = res)));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: quizzesABC(),
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes, onDeleteQuiz },
      onQuizzesChange,
    });
    dragRow('3', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [3, 1, 2]));
    fireEvent.click(screen.getByLabelText(listT.deleteAria('B')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(onDeleteQuiz).toHaveBeenCalledWith(2));
    await reorder.reject(0);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    await act(async () => resolveDelete());
    expect(shownIds()).toEqual(['1', '3']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 3]);
  });

  it('réordre refusé après « Créer un quiz » : le brouillon garde sa saisie, la sidebar ne le reçoit pas', async () => {
    const reorder = deferredReorder();
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.change(screen.getByPlaceholderText(formT.titlePlaceholder), {
      target: { value: 'Brouillon' },
    });
    await reorder.reject(0);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    // Le quiz ajouté pendant le PATCH (absent de l'ordre rétabli) reste dans la liste de travail.
    expect(screen.getByText(editorT.newQuizTitle)).toBeTruthy();
    expect((screen.getByPlaceholderText(formT.titlePlaceholder) as HTMLInputElement).value).toBe(
      'Brouillon'
    );
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 2]);
  });

  it('réordre refusé après la suppression d’un quiz : le quiz supprimé ne revient pas', async () => {
    const reorder = deferredReorder();
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes, onDeleteQuiz: vi.fn(async () => {}) },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByLabelText(listT.deleteAria('B')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(screen.queryByText('B')).toBeNull());
    await reorder.reject(0);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['1']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1]);
  });

  /** Deux réordres : [1,2,3] → [2,1,3] (PATCH 0), puis → [3,2,1] (PATCH 1, en file). */
  async function twoReorders() {
    const reorder = deferredReorder();
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: quizzesABC(),
      handlers: { onReorderQuizzes: reorder.onReorderQuizzes },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1, 3]));
    dragRow('3', '2');
    expect(shownIds()).toEqual(['3', '2', '1']);
    // Le second PATCH attend la réponse du premier : le serveur les reçoit dans l'ordre.
    await act(async () => {});
    expect(reorder.onReorderQuizzes).toHaveBeenCalledTimes(1);
    return { ...reorder, onQuizzesChange };
  }

  it('réordres chevauchants : premier refusé, second réussi → l’ordre du second reste', async () => {
    const { onReorderQuizzes, reject, resolve, onQuizzesChange } = await twoReorders();
    await reject(0);
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledTimes(2));
    expect(onReorderQuizzes).toHaveBeenLastCalledWith(42, [3, 2, 1]);
    await resolve(1);
    expect(shownIds()).toEqual(['3', '2', '1']);
    expect(lastSidebar(onQuizzesChange)).toEqual([3, 2, 1]);
    expect(screen.queryByText(editorT.reorderError)).toBeNull();
  });

  it('réordres chevauchants : deux refus → l’ordre confirmé (initial) revient', async () => {
    const { onReorderQuizzes, reject, onQuizzesChange } = await twoReorders();
    await reject(0);
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledTimes(2));
    await reject(1);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['1', '2', '3']);
    expect(lastSidebar(onQuizzesChange)).toEqual([1, 2, 3]);
  });

  it('réordres chevauchants : premier réussi, second refusé → l’ordre du premier revient', async () => {
    const { onReorderQuizzes, resolve, reject, onQuizzesChange } = await twoReorders();
    await resolve(0);
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledTimes(2));
    await reject(1);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(lastSidebar(onQuizzesChange)).toEqual([2, 1, 3]);
  });

  it('réordre refusé : l’ordre rétabli est celui lu au serveur, pas celui de la sidebar', async () => {
    const onReorderQuizzes = vi.fn().mockRejectedValue(new Error('403'));
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: {
        onReorderQuizzes,
        onFetchQuizzes: vi.fn(async () => [
          makeQuiz({ id: 2, title: 'B' }),
          makeQuiz({ id: 1, title: 'A' }),
        ]),
      },
    });
    await waitFor(() => expect(shownIds()).toEqual(['2', '1']));
    dragRow('1', '2');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [1, 2]));
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['2', '1']);
  });

  // ─── Lecture de la liste et réordres (revue #246) ───

  /**
   * Éditeur dont la 1re lecture de liste rend [A,B,C] ; la 2e (relancée par un aller-retour
   * « Créer un quiz » → « Annuler ») est rendue par `secondRead` (différée si absente).
   */
  async function renderWithRelist(
    onReorderQuizzes: (courseId: number, ids: number[]) => Promise<void>,
    secondRead?: Quiz[],
    onQuizzesChange = vi.fn(),
    otherHandlers: QuizEditorHandlers = {}
  ) {
    let resolveRead!: (quizzes: Quiz[]) => void;
    const onFetchQuizzes = vi
      .fn()
      .mockResolvedValueOnce(quizzesABC())
      .mockImplementationOnce(() =>
        secondRead ? Promise.resolve(secondRead) : new Promise<Quiz[]>((res) => (resolveRead = res))
      );
    renderEditor({
      handlers: { ...otherHandlers, onFetchQuizzes, onReorderQuizzes },
      onQuizzesChange,
    });
    await waitFor(() => expect(shownIds()).toEqual(['1', '2', '3']));
    const relist = async () => {
      fireEvent.click(screen.getByText(listT.create));
      fireEvent.click(screen.getByText(formT.cancel));
      await waitFor(() => expect(onFetchQuizzes).toHaveBeenCalledTimes(2));
      await act(async () => {});
    };
    return {
      onQuizzesChange,
      relist,
      resolveRead: (q: Quiz[]) => act(async () => resolveRead(q)),
      // Hors `act` : pour faire répondre la lecture et une autre suite dans le même lot.
      answerRead: (q: Quiz[]) => resolveRead(q),
    };
  }

  /** Laisse passer les microtâches et une macrotâche, sans rendu tant qu'on est dans un `act`. */
  const flushTask = () => new Promise((r) => setTimeout(r, 0));

  it('lecture servie avant un réordre lancé pendant le chargement : l’ordre réordonné reste', async () => {
    const reorder = deferredReorder();
    const { onQuizzesChange, relist, resolveRead } = await renderWithRelist(reorder.onReorderQuizzes);
    await relist(); // lecture en vol, liste toujours réordonnable
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1, 3]));
    await reorder.resolve(0);
    // Lecture servie avant le commit du PATCH : ancien ordre, mais un titre à jour.
    await resolveRead([
      makeQuiz({ id: 1, title: 'A' }),
      makeQuiz({ id: 2, title: 'B lu' }),
      makeQuiz({ id: 3, title: 'C' }),
    ]);
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(screen.getByText('B lu')).toBeTruthy(); // contenu lu pris, ordre courant gardé
    expect(lastSidebar(onQuizzesChange)).toEqual([2, 1, 3]);
    // Réordre suivant refusé : retour à l'ordre confirmé par le PATCH, pas à celui de la lecture.
    dragRow('3', '2');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [3, 2, 1]));
    await reorder.reject(1);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(lastSidebar(onQuizzesChange)).toEqual([2, 1, 3]);
  });

  it('lecture répondue pendant qu’un PATCH de réordre est en vol : l’ordre lu n’est pas confirmé', async () => {
    const reorder = deferredReorder();
    const { onQuizzesChange, relist } = await renderWithRelist(
      reorder.onReorderQuizzes,
      quizzesABC() // ordre initial, lu pendant que le 2e PATCH est en vol
    );
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1, 3]));
    dragRow('3', '2');
    await reorder.resolve(0);
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [3, 2, 1]));
    await relist();
    expect(shownIds()).toEqual(['3', '2', '1']);
    await reorder.reject(1);
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(lastSidebar(onQuizzesChange)).toEqual([2, 1, 3]);
  });

  it('lecture sans réordre entre-temps : l’ordre lu est appliqué et confirmé', async () => {
    const onReorderQuizzes = vi.fn().mockRejectedValue(new Error('403'));
    const { onQuizzesChange, relist } = await renderWithRelist(onReorderQuizzes, [
      makeQuiz({ id: 3, title: 'C' }),
      makeQuiz({ id: 1, title: 'A' }),
      makeQuiz({ id: 2, title: 'B' }),
    ]);
    await relist();
    expect(shownIds()).toEqual(['3', '1', '2']);
    dragRow('1', '3');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [1, 3, 2]));
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['3', '1', '2']);
    expect(lastSidebar(onQuizzesChange)).toEqual([3, 1, 2]);
  });

  it('lecture (ordre courant gardé) puis réordre refusé sans rendu entre les deux : le contenu lu reste', async () => {
    // Les deux réponses arrivent dans le même `act` : le retour arrière doit partir de la liste
    // lue (ref à jour), pas de celle du dernier rendu, qui effacerait « B lu ».
    const reorder = deferredReorder();
    const { onQuizzesChange, relist, answerRead } = await renderWithRelist(reorder.onReorderQuizzes);
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1, 3]));
    dragRow('3', '2');
    await reorder.resolve(0);
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [3, 2, 1]));
    await relist(); // lecture en vol pendant le 2e PATCH : ordre courant gardé à sa réponse
    await act(async () => {
      answerRead([
        makeQuiz({ id: 1, title: 'A' }),
        makeQuiz({ id: 2, title: 'B lu' }),
        makeQuiz({ id: 3, title: 'C' }),
      ]);
      await flushTask();
      reorder.rejectInBatch(1);
      await flushTask();
    });
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(screen.getByText('B lu')).toBeTruthy();
    const sidebar = onQuizzesChange.mock.calls.at(-1)![0] as Quiz[];
    expect(sidebar.map((q) => q.title)).toEqual(['B lu', 'A', 'C']);
  });

  it('lecture (ordre lu appliqué) puis suppression répondue sans rendu entre les deux : le contenu lu reste', async () => {
    // Aucun réordre en vol : l'ordre lu est appliqué. La suppression répondue dans le même lot
    // doit partir de la liste lue (ref à jour), pas de celle du dernier rendu.
    let resolveDelete!: () => void;
    const onDeleteQuiz = vi.fn(() => new Promise<void>((res) => (resolveDelete = res)));
    const { onQuizzesChange, relist, answerRead } = await renderWithRelist(
      vi.fn(async () => {}),
      undefined,
      vi.fn(),
      { onDeleteQuiz }
    );
    await relist();
    fireEvent.click(screen.getByLabelText(listT.deleteAria('B')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(onDeleteQuiz).toHaveBeenCalledWith(2));
    await act(async () => {
      answerRead([
        makeQuiz({ id: 3, title: 'C' }),
        makeQuiz({ id: 1, title: 'A lu' }),
        makeQuiz({ id: 2, title: 'B' }),
      ]);
      await flushTask();
      resolveDelete();
      await flushTask();
    });
    expect(shownIds()).toEqual(['3', '1']);
    expect(screen.getByText('A lu')).toBeTruthy();
    const sidebar = onQuizzesChange.mock.calls.at(-1)![0] as Quiz[];
    expect(sidebar.map((q) => q.title)).toEqual(['C', 'A lu']);
  });

  // ─── Toute écriture de la liste passe par applyQuizzes (revue #246) ───
  // Chaque test fait arriver deux suites dans le même `act`, sans rendu entre elles : la seconde
  // doit partir de la liste écrite par la première (ref), pas de celle du dernier rendu.

  it('détail du crayon puis réordre refusé sans rendu entre les deux : le formulaire garde ses questions et les enregistre', async () => {
    const reorder = deferredReorder();
    const onUpdateQuiz = vi.fn(async (_id: number, quiz: Quiz) => quiz);
    const { answerDetail } = renderWithSlowDetail({
      onReorderQuizzes: reorder.onReorderQuizzes,
      onUpdateQuiz,
    });
    fireEvent.click(screen.getByLabelText(listT.editAria('A')));
    dragRow('1', '2');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    await act(async () => {
      answerDetail();
      await flushTask();
      reorder.rejectInBatch(0);
      await flushTask();
    });
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    expect(screen.getByText(editorT.editQuizTitle)).toBeTruthy();
    expect(screen.getByText('Énoncé de A')).toBeTruthy();
    // « Enregistrer » envoie la question chargée, pas `questions: []` (qui la supprimerait).
    fireEvent.click(screen.getByText(formT.save));
    await waitFor(() => expect(onUpdateQuiz).toHaveBeenCalled());
    expect(onUpdateQuiz.mock.calls[0][1].questions!.map((q) => q.id)).toEqual([7]);
  });

  const attemptOf = (attemptId: number, studentName: string): ReviewAttempt => ({
    attemptId,
    attemptNo: 1,
    studentName,
    submittedAt: '2026-09-02T08:30:00Z',
    noVerdictFailures: 1,
  });

  /** A, puis B avec 3 « à revoir » ; réordre [2, 1] en vol, vue « à revoir » de B ouverte. */
  async function reviewDuringReorder(onFetchReviewAttempts: () => Promise<ReviewAttempt[]>) {
    const reorder = deferredReorder();
    let resolveRegrade!: () => void;
    const onRegradeAttempt = vi.fn(() => new Promise<void>((res) => (resolveRegrade = res)));
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [
        makeQuiz({ id: 1, title: 'A' }),
        makeQuiz({ id: 2, title: 'B', reviewAttemptCount: 3 }),
      ],
      handlers: {
        onReorderQuizzes: reorder.onReorderQuizzes,
        onFetchReviewAttempts: vi.fn(onFetchReviewAttempts),
        onRegradeAttempt,
      },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(reorder.onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1]));
    fireEvent.click(screen.getByLabelText(listT.reviewAria('B', 3)));
    expect(await screen.findByText(editorT.reviewTitle)).toBeTruthy();
    /** Pastille de B : dans la sidebar ET dans la liste, après retour. */
    const expectBadge = async (count: number) => {
      const sidebar = onQuizzesChange.mock.calls.at(-1)![0] as Quiz[];
      expect(sidebar.find((q) => q.id === 2)!.reviewAttemptCount).toBe(count);
      fireEvent.click(screen.getByLabelText(/retour/i));
      expect(await screen.findByText(editorT.listTitle)).toBeTruthy();
      expect(screen.getByText(listT.reviewBadge(count))).toBeTruthy();
    };
    return { reorder, resolveRegrade: () => resolveRegrade(), expectBadge };
  }

  it('compte « à revoir » lu puis réordre refusé sans rendu entre les deux : la pastille garde le compte lu', async () => {
    let resolveAttempts!: (a: ReviewAttempt[]) => void;
    const { reorder, expectBadge } = await reviewDuringReorder(
      () => new Promise<ReviewAttempt[]>((res) => (resolveAttempts = res))
    );
    await act(async () => {
      resolveAttempts([attemptOf(81, 'Éva Test')]); // le serveur n'en compte plus qu'une
      await flushTask();
      reorder.rejectInBatch(0);
      await flushTask();
    });
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    await expectBadge(1);
  });

  it('relance acceptée puis réordre refusé sans rendu entre les deux : la pastille garde le décompte', async () => {
    const { reorder, resolveRegrade, expectBadge } = await reviewDuringReorder(async () => [
      attemptOf(81, 'Éva'),
      attemptOf(82, 'Léo'),
      attemptOf(83, 'Zoé'),
    ]);
    fireEvent.click(await screen.findByLabelText(reviewT.regradeAria('Éva', 1)));
    await act(async () => {
      resolveRegrade();
      await flushTask();
      reorder.rejectInBatch(0);
      await flushTask();
    });
    expect(await screen.findByText(editorT.reorderError)).toBeTruthy();
    await expectBadge(2);
  });

  it('lecture de liste appliquée puis réordre relâché sans rendu entre les deux : les méta lues restent', async () => {
    // Le rappel de réordre est celui du dernier rendu : il doit partir de la liste lue (ref),
    // pas des entrées de ce rendu, qui effaceraient « B lu ».
    const onReorderQuizzes = vi.fn(async () => {});
    const { onQuizzesChange, relist, answerRead } = await renderWithRelist(onReorderQuizzes);
    await relist(); // lecture en vol, aucun réordre : son ordre sera appliqué
    const grip = startDrag('2', '1');
    await act(async () => {
      answerRead([
        makeQuiz({ id: 1, title: 'A' }),
        makeQuiz({ id: 2, title: 'B lu' }),
        makeQuiz({ id: 3, title: 'C' }),
      ]);
      await flushTask();
      window.dispatchEvent(new Event('pointerup'));
      await flushTask();
    });
    fireEvent.click(grip);
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledWith(42, [2, 1, 3]));
    expect(shownIds()).toEqual(['2', '1', '3']);
    expect(screen.getByText('B lu')).toBeTruthy();
    const sidebar = onQuizzesChange.mock.calls.at(-1)![0] as Quiz[];
    expect(sidebar.map((q) => q.title)).toEqual(['B lu', 'A', 'C']);
  });

  it('« Annuler » d’une création puis suppression d’un quiz : le brouillon annulé ne revient pas', async () => {
    // « Annuler » rétablit l'instantané dans la liste COURANTE aussi : une écriture suivante
    // (suppression) qui en part ne doit pas y retrouver le brouillon abandonné.
    const onQuizzesChange = vi.fn();
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onDeleteQuiz: vi.fn(async () => {}) },
      onQuizzesChange,
    });
    fireEvent.click(screen.getByText(listT.create));
    fireEvent.click(screen.getByText(formT.cancel));
    expect(shownIds()).toEqual(['1', '2']);
    fireEvent.click(screen.getByLabelText(listT.deleteAria('B')));
    fireEvent.click(screen.getByText('Supprimer'));
    await waitFor(() => expect(lastSidebar(onQuizzesChange)).toEqual([1]));
    expect(shownIds()).toEqual(['1']);
  });

  it('exception du parent pendant un retour arrière : la file des réordres n’est pas bloquée', async () => {
    const onReorderQuizzes = vi
      .fn()
      .mockRejectedValueOnce(new Error('403'))
      .mockResolvedValueOnce(undefined);
    const onQuizzesChange = vi
      .fn()
      .mockImplementationOnce(() => {})
      .mockImplementationOnce(() => {
        throw new Error('parent');
      });
    renderEditor({
      quizzes: [makeQuiz({ id: 1, title: 'A' }), makeQuiz({ id: 2, title: 'B' })],
      handlers: { onReorderQuizzes },
      onQuizzesChange,
    });
    dragRow('2', '1');
    await waitFor(() => expect(onQuizzesChange).toHaveBeenCalledTimes(2));
    await act(async () => {});
    dragRow('2', '1');
    await waitFor(() => expect(onReorderQuizzes).toHaveBeenCalledTimes(2));
  });
});
