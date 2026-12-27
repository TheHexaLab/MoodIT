import { describe, it, expect, vi, beforeEach } from 'vitest';

/**
 * Tests de la couche « API » du Dashboard (dashboardApi.ts).
 *
 * Stratégie : on mocke le helper apiFetch (déjà testé à part) pour renvoyer des Response
 * factices ({ ok, status, json }). On vérifie :
 *   - l’URL / la méthode / le corps appelés,
 *   - le MAPPING des réponses (toQuiz / toQuizMeta, forums, votes…),
 *   - les chemins d’erreur (res.ok=false → throw),
 *   - le cas 202 (submitQuiz → { attemptId }) et 409 (établissement → DUPLICATE_DOMAIN),
 *   - les trois 409 de submitQuiz : « en_cours » (→ SubmissionInProgressError, attemptId
 *     numérique seulement), « relance » et « déjà soumis » (→ SubmissionRejectedError), puis
 *     ses 400 (refus métier de core) et 413 (limite du gateway),
 *   - fetchAttemptStatus (pending / done / review, 404 → gone), fetchReviewAttempts et
 *     regradeAttempt (tentatives à revoir par l’enseignant).
 */

// Mock du helper réseau : chaque test contrôle la Response renvoyée.
vi.mock('../../helpers/api.ts', () => ({
  apiFetch: vi.fn(),
}));

import { apiFetch } from '../../helpers/api.ts';
import { QuizSaveRejectedError } from '../../components/QuizEditor/editorTypes.ts';
import {
  ExecutionBusyError,
  SubmissionInProgressError,
  SubmissionRejectedError,
} from '../../components/MainPanel/QuizView/quizAttempt.ts';
import {
  fetchPrograms,
  fetchCourses,
  fetchQuiz,
  fetchQuizForEdit,
  fetchPublishedQuizzes,
  fetchQuizzes,
  fetchQuestionTypes,
  fetchLanguages,
  submitQuiz,
  fetchAttemptStatus,
  fetchQuizAttempts,
  fetchAttemptResult,
  fetchReviewAttempts,
  regradeAttempt,
  manualGradeAttempt,
  evaluateCode,
  runCode,
  createQuiz,
  updateQuiz,
  deleteQuiz,
  reorderQuizzes,
  createEstablishment,
  updateEstablishment,
  DUPLICATE_DOMAIN,
  fetchThreads,
  fetchReplies,
  votePost,
  sendMessage,
  fetchAnnouncements,
  createAnnouncement,
  updateAnnouncement,
} from './dashboardApi.ts';

const mockedApiFetch = apiFetch as unknown as ReturnType<typeof vi.fn>;

/** Fabrique une Response factice. */
function res(body: unknown, init: { ok?: boolean; status?: number } = {}): Response {
  return {
    ok: init.ok ?? true,
    status: init.status ?? 200,
    json: async () => body,
  } as Response;
}

/** Réponse d’erreur (ok=false). */
function errRes(status = 500): Response {
  return res({}, { ok: false, status });
}

/** Renvoie l’URL/l’init du n-ième appel à apiFetch. */
function callArgs(n = 0): [string, RequestInit | undefined] {
  return mockedApiFetch.mock.calls[n] as [string, RequestInit | undefined];
}

beforeEach(() => {
  mockedApiFetch.mockReset();
  localStorage.clear();
  localStorage.setItem('moodit_user_id', '7');
});

// ── Programmes / cours ─────────────────────────────────────────────────────────

describe('fetchPrograms', () => {
  it('appelle l’endpoint utilisateur et vide les cours de chaque programme', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ id: 1, name: 'P1' }, { id: 2, name: 'P2' }]));
    const out = await fetchPrograms();
    expect(callArgs()[0]).toBe('/api/users/7/programs');
    expect(out).toEqual([
      { id: 1, name: 'P1', courses: [] },
      { id: 2, name: 'P2', courses: [] },
    ]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchPrograms()).rejects.toThrow('Échec chargement des programmes');
  });
});

describe('fetchCourses', () => {
  it('mappe cours + forums (fTypeName→fType) + quizzes', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res([
        {
          id: 10,
          title: 'Cours A',
          code: 'CA',
          forums: [{ id: 100, title: 'Général', position: 0, fTypeName: 'Discussion' }],
          quizzes: [
            {
              id: 200,
              title: 'Q1',
              position: 1,
              isPublished: true,
              isDaily: false,
              createdAt: '2026-01-01',
            },
          ],
        },
      ])
    );
    const out = await fetchCourses(3);
    expect(callArgs()[0]).toBe('/api/users/7/programs/3/enrollments');
    expect(out).toEqual([
      {
        id: 10,
        title: 'Cours A',
        code: 'CA',
        forums: [{ id: 100, title: 'Général', position: 0, fType: 'Discussion' }],
        quizzes: [
          {
            id: 200,
            title: 'Q1',
            position: 1,
            isPublished: true,
            isDaily: false,
            createdAt: '2026-01-01',
          },
        ],
      },
    ]);
  });

  it('tolère forums/quizzes absents (défaut []) ', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ id: 11, title: 'B', code: 'CB' }]));
    const out = await fetchCourses(3);
    expect(out[0].forums).toEqual([]);
    expect(out[0].quizzes).toEqual([]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchCourses(3)).rejects.toThrow('Échec chargement des cours');
  });
});

// ── Quiz (lecture + mapping toQuiz / toQuizMeta) ────────────────────────────────

const quizDetailResponse = {
  id: 5,
  title: 'Détail',
  position: 2,
  isPublished: true,
  isDaily: false,
  allowRetry: true,
  manualReview: false,
  questions: [
    {
      id: 50,
      prompt: 'P?',
      qType: 'single_choice',
      qTypeId: 2,
      totalScore: 1,
      orderIndex: 0,
      language: null,
      startCode: null,
      execTimeoutMs: 5000,
      answers: [{ id: 500, content: 'A', isCorrect: true }],
      dragItems: [{ id: 600, content: 'D', correctOrder: 1, groupName: 'G' }],
      groups: ['G'],
      testCases: [{ name: 't', harnessCode: 'x', weight: 1 }],
    },
  ],
};

describe('fetchQuiz', () => {
  it('appelle /api/quizzes/:id et mappe via toQuiz', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(quizDetailResponse));
    const out = await fetchQuiz(5);
    expect(callArgs()[0]).toBe('/api/quizzes/5');
    expect(out).toEqual({
      id: 5,
      title: 'Détail',
      position: 2,
      isPublished: true,
      isDaily: false,
      allowRetry: true,
      manualReview: false,
      questions: [
        {
          id: 50,
          prompt: 'P?',
          qType: 'single_choice',
          qTypeId: 2,
          totalScore: 1,
          orderIndex: 0,
          language: null,
          startCode: null,
          execTimeoutMs: 5000,
          answers: [{ id: 500, content: 'A', isCorrect: true }],
          dragItems: [{ id: 600, content: 'D', correctOrder: 1, groupName: 'G' }],
          groups: ['G'],
          testCases: [{ name: 't', harnessCode: 'x', weight: 1 }],
        },
      ],
    });
  });

  it('tolère une question sans answers ni dragItems (champs laissés undefined)', async () => {
    const bare: Record<string, unknown> = { ...quizDetailResponse.questions[0] };
    delete bare.answers;
    delete bare.dragItems;
    mockedApiFetch.mockResolvedValueOnce(res({ ...quizDetailResponse, questions: [bare] }));
    const out = await fetchQuiz(5);
    const [question] = out.questions ?? [];
    expect(question.answers).toBeUndefined();
    expect(question.dragItems).toBeUndefined();
    expect(question.id).toBe(50);
  });

  it('tolère questions absentes (défaut [])', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res({ id: 6, title: 'T', position: 0, isPublished: false, isDaily: false, allowRetry: false })
    );
    const out = await fetchQuiz(6);
    expect(out.questions).toEqual([]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchQuiz(5)).rejects.toThrow('Échec chargement du quiz');
  });
});

describe('fetchQuizForEdit', () => {
  it('appelle /api/quizzes/:id/edit', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(quizDetailResponse));
    const out = await fetchQuizForEdit(5);
    expect(callArgs()[0]).toBe('/api/quizzes/5/edit');
    expect(out.id).toBe(5);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchQuizForEdit(5)).rejects.toThrow('Échec chargement du quiz');
  });
});

describe('fetchPublishedQuizzes', () => {
  it('appelle /api/courses/:id/quizzes et mappe via toQuizMeta', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res([
        {
          id: 1,
          title: 'M',
          position: 0,
          isPublished: true,
          isDaily: false,
          allowRetry: false,
          manualReview: true,
          questionCount: 3,
        },
      ])
    );
    const out = await fetchPublishedQuizzes(9);
    expect(callArgs()[0]).toBe('/api/courses/9/quizzes');
    expect(out).toEqual([
      {
        id: 1,
        title: 'M',
        position: 0,
        isPublished: true,
        isDaily: false,
        allowRetry: false,
        manualReview: true,
        questionCount: 3,
      },
    ]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchPublishedQuizzes(9)).rejects.toThrow('Échec chargement des quiz publiés');
  });
});

describe('fetchQuizzes', () => {
  it('appelle la route /manage', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([]));
    await fetchQuizzes(9);
    expect(callArgs()[0]).toBe('/api/courses/9/quizzes/manage');
  });

  it('garde le nombre de tentatives à revoir, sans quoi la pastille ne s’affiche jamais', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res([
        { id: 1, title: 'A', reviewAttemptCount: 2 },
        { id: 2, title: 'B', reviewAttemptCount: 0 },
      ])
    );
    const out = await fetchQuizzes(9);
    expect(out.map((q) => q.reviewAttemptCount)).toEqual([2, 0]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchQuizzes(9)).rejects.toThrow('Échec chargement des quiz');
  });
});

describe('fetchQuestionTypes', () => {
  it('renvoie la liste brute', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ id: 1, name: 'Vrai/Faux' }]));
    const out = await fetchQuestionTypes();
    expect(callArgs()[0]).toBe('/api/question-types');
    expect(out).toEqual([{ id: 1, name: 'Vrai/Faux' }]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchQuestionTypes()).rejects.toThrow('Échec chargement des types de question');
  });
});

describe('fetchLanguages', () => {
  it('renvoie la liste brute', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ id: 1, name: 'Python' }]));
    const out = await fetchLanguages();
    expect(callArgs()[0]).toBe('/api/languages');
    expect(out).toEqual([{ id: 1, name: 'Python' }]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchLanguages()).rejects.toThrow('Échec chargement des langages');
  });
});

// ── Soumission asynchrone (202) ────────────────────────────────────────────────

describe('fetchAttemptStatus', () => {
  it.each([
    ['200 pending', 'pending', { ok: true, status: 200, json: async () => ({ status: 'pending' }) }],
    ['200 done', 'done', { ok: true, status: 200, json: async () => ({ status: 'done' }) }],
    ['200 review', 'review', { ok: true, status: 200, json: async () => ({ status: 'review' }) }],
    ['404 (tentative supprimée)', 'gone', { ok: false, status: 404, json: async () => ({}) }],
  ])('%s → %s', async (_case, expected, response) => {
    mockedApiFetch.mockResolvedValueOnce(response as unknown as Response);
    expect(await fetchAttemptStatus(5, 9)).toBe(expected);
    expect(callArgs()[0]).toBe('/api/quizzes/5/attempts/9/status');
  });

  it.each([
    ['500', { ok: false, status: 500, json: async () => ({}) }],
    ['statut inconnu', { ok: true, status: 200, json: async () => ({ status: 'autre' }) }],
  ])('%s → erreur (l’attente continue)', async (_case, response) => {
    mockedApiFetch.mockResolvedValueOnce(response as unknown as Response);
    await expect(fetchAttemptStatus(5, 9)).rejects.toThrow();
  });
});

describe('submitQuiz', () => {
  it('POST vers /api/quizzes/:id/submissions et renvoie { attemptId } (202)', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({ attemptId: 42 }, { ok: true, status: 202 }));
    const submission = { quizId: 5, answers: [{ questionId: 50, answerIds: [500] }] };
    const out = await submitQuiz(submission);
    const [url, init] = callArgs();
    expect(url).toBe('/api/quizzes/5/submissions');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual(submission);
    expect(out).toEqual({ attemptId: 42 });
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(500));
    await expect(
      submitQuiz({ quizId: 5, answers: [] })
    ).rejects.toThrow('Échec de la soumission du quiz');
  });

  it('409 « en_cours » avec attemptId → SubmissionInProgressError portant cet id', async () => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 409,
      text: async () => '{"cause":"en_cours","message":"…","attemptId":6}',
    } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionInProgressError);
    expect((error as SubmissionInProgressError).attemptId).toBe(6);
  });

  it.each([
    ['chaîne', '"6"'],
    ['null', 'null'],
  ])('409 « en_cours » avec attemptId non numérique (%s) → SubmissionInProgressError sans id', async (_kind, raw) => {
    // Un id mal typé ne doit pas passer pour celui de la tentative en correction : l'attente
    // retombe alors sur sa reconnaissance sans id.
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 409,
      text: async () => `{"cause":"en_cours","message":"…","attemptId":${raw}}`,
    } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionInProgressError);
    expect((error as SubmissionInProgressError).attemptId).toBeUndefined();
  });

  it('409 JSON de cause « en_cours » (correction déjà en cours) → SubmissionInProgressError', async () => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 409,
      text: async () => '{"cause":"en_cours","message":"Une correction de ce quiz est déjà en cours."}',
    } as Response);
    await expect(submitQuiz({ quizId: 5, answers: [] })).rejects.toBeInstanceOf(
      SubmissionInProgressError
    );
  });

  it('409 JSON de cause « relance » (recorrection par l’enseignant) → refus temporaire, sans attente', async () => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 409,
      text: async () =>
        '{"cause":"relance","message":"Votre tentative précédente est en cours de recorrection par votre enseignant. Réessayez plus tard."}',
    } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionRejectedError);
    expect(error).not.toBeInstanceOf(SubmissionInProgressError);
    expect((error as SubmissionRejectedError).reason).toBe('regrading');
  });

  it.each([
    ['texte exact de core', 'Quiz already submitted'],
    ['texte exact entouré d’espaces et de sauts de ligne', '  Quiz already submitted\n'],
  ])('409 %s (tentative unique déjà consommée) → refus définitif « déjà soumis », sans attente', async (_case, body) => {
    mockedApiFetch.mockResolvedValueOnce({ ok: false, status: 409, text: async () => body } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionRejectedError);
    expect((error as SubmissionRejectedError).reason).toBe('alreadySubmitted');
  });

  it.each([
    // Autre 409 texte de core (GlobalExceptionHandler.handleDataIntegrity) : à réessayer.
    ['texte d’une contrainte', 'Contrainte non respectée : cette valeur existe déjà ou est invalide.'],
    ['espaces seuls', '   '],
    ['JSON tableau', '[]'],
    ['JSON chaîne', '"x"'],
    ['JSON nombre', '42'],
    ['JSON d’une autre cause', '{"cause":"autre"}'],
    ['JSON illisible', '{pas du json'],
    ['JSON null', 'null'],
    ['corps vide', ''],
  ])('409 %s → échec ordinaire, pas d’attente', async (_case, body) => {
    mockedApiFetch.mockResolvedValueOnce({ ok: false, status: 409, text: async () => body } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(SubmissionInProgressError);
    expect((error as Error).message).toBe('Échec de la soumission du quiz');
  });

  it.each([
    ['texte brut de core', 'Question 2 : le code soumis dépasse 100000 caractères.\n',
      'Question 2 : le code soumis dépasse 100000 caractères.'],
    // Corps JSON = erreur générique de Spring (anglais, technique) : jamais montrée à l'étudiant.
    ['erreur JSON de Spring', '{"status":400,"detail":"Failed to read request"}', ''],
    ['JSON illisible', '{pas du json', ''],
    ['corps vide', '', ''],
  ])('400 (%s) → SubmissionRejectedError avec le message lisible', async (_case, body, message) => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 400,
      text: async () => body,
    } as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionRejectedError);
    expect((error as Error).message).toBe(message);
  });

  it('413 du gateway (corps trop gros) → SubmissionRejectedError de raison tooLarge', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(413));
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionRejectedError);
    expect((error as SubmissionRejectedError).reason).toBe('tooLarge');
  });

  it('400 dont le corps ne se lit pas → SubmissionRejectedError sans message', async () => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 400,
      text: async () => {
        throw new Error('flux coupé');
      },
    } as unknown as Response);
    const error = await submitQuiz({ quizId: 5, answers: [] }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SubmissionRejectedError);
    expect((error as Error).message).toBe('');
  });
});

describe('fetchQuizAttempts', () => {
  it('renvoie la liste des tentatives', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res([{ id: 1, attemptNo: 1, earned: 2, max: 3, submittedAt: '2026-01-01' }])
    );
    const out = await fetchQuizAttempts(5);
    expect(callArgs()[0]).toBe('/api/quizzes/5/attempts');
    expect(out).toEqual([{ id: 1, attemptNo: 1, earned: 2, max: 3, submittedAt: '2026-01-01' }]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchQuizAttempts(5)).rejects.toThrow('Échec chargement des tentatives');
  });
});

describe('fetchAttemptResult', () => {
  it('appelle /api/quizzes/:id/attempts/:attemptId', async () => {
    const result = { quizId: 5, attemptId: 1, earned: 2, max: 3, questions: [] };
    mockedApiFetch.mockResolvedValueOnce(res(result));
    const out = await fetchAttemptResult(5, 1);
    expect(callArgs()[0]).toBe('/api/quizzes/5/attempts/1');
    expect(out).toEqual(result);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchAttemptResult(5, 1)).rejects.toThrow('Échec chargement de la tentative');
  });
});

describe('tentatives à revoir (#116)', () => {
  it('fetchReviewAttempts : GET /api/quizzes/:id/review-attempts', async () => {
    const list = [{ attemptId: 81, attemptNo: 2, studentName: 'Éva', noVerdictFailures: 3 }];
    mockedApiFetch.mockResolvedValueOnce(res(list));
    await expect(fetchReviewAttempts(5)).resolves.toEqual(list);
    expect(callArgs()[0]).toBe('/api/quizzes/5/review-attempts');
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchReviewAttempts(5)).rejects.toThrow('Échec chargement des tentatives à revoir');
  });

  it('regradeAttempt : POST /api/quizzes/:id/attempts/:attemptId/regrade', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(null, { status: 202 }));
    await regradeAttempt(5, 81);
    expect(callArgs()[0]).toBe('/api/quizzes/5/attempts/81/regrade');
    expect(callArgs()[1]).toMatchObject({ method: 'POST' });
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(regradeAttempt(5, 81)).rejects.toThrow('Échec de la relance de la correction');
  });

  it('manualGradeAttempt : POST /api/quizzes/:id/attempts/:attemptId/manual-grade, verdicts en JSON', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(null, { status: 204 }));
    await manualGradeAttempt(5, 81, { 90: true });
    expect(callArgs()[0]).toBe('/api/quizzes/5/attempts/81/manual-grade');
    expect(callArgs()[1]).toMatchObject({ method: 'POST', body: JSON.stringify({ verdicts: { 90: true } }) });
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(manualGradeAttempt(5, 81, {})).rejects.toThrow('Échec de la notation manuelle');
  });
});

// ── Exécution de code ──────────────────────────────────────────────────────────

describe('evaluateCode', () => {
  it('POST /exec/evaluate avec language, code et harnais projetés', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ name: 't', passed: true, weight: 1 }]));
    const out = await evaluateCode({
      language: 'Python',
      code: 'print(1)',
      testCases: [
        { name: 't', harnessCode: 'assert', weight: 1, extra: 'ignoré' } as never,
      ],
    });
    const [url, init] = callArgs();
    expect(url).toBe('/exec/evaluate');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({
      language: 'Python',
      code: 'print(1)',
      testCases: [{ name: 't', harnessCode: 'assert', weight: 1 }],
    });
    expect(out).toEqual([{ name: 't', passed: true, weight: 1 }]);
  });

  it('transmet le temps limite du prof (execTimeoutMs → timeoutMs du corps)', async () => {
    // Sans cette assertion, retirer timeoutMs du corps ne faisait échouer aucun test :
    // « Tester » deviendrait silencieusement sourd au temps limite choisi par le prof.
    mockedApiFetch.mockResolvedValueOnce(res([{ name: 't', passed: true, weight: 1 }]));
    await evaluateCode({
      language: 'Python',
      code: 'print(1)',
      execTimeoutMs: 5000,
      testCases: [{ id: 1, name: 't', harnessCode: 'assert', weight: 1 }],
    });
    const [, init] = callArgs();
    expect(JSON.parse(init?.body as string).timeoutMs).toBe(5000);
  });

  it('transmet le code de départ (startCode), qui dit quel nom l’énoncé impose', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ name: 't', passed: true, weight: 1 }]));
    await evaluateCode({
      language: 'Python',
      code: 'def sum(l): return 6',
      startCode: 'def sum(l):\n    pass',
      testCases: [{ id: 1, name: 't', harnessCode: 'return sum([1]) == 6', weight: 1 }],
    });
    const [, init] = callArgs();
    expect(JSON.parse(init?.body as string).startCode).toBe('def sum(l):\n    pass');
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(
      evaluateCode({ language: 'Python', code: '', testCases: [] })
    ).rejects.toThrow("Échec de l'évaluation du code");
  });

  it('429 (trop d’exécutions) → ExecutionBusyError', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(429));
    await expect(
      evaluateCode({ language: 'Python', code: '', testCases: [] })
    ).rejects.toBeInstanceOf(ExecutionBusyError);
  });
});

describe('runCode', () => {
  it('POST /exec/run avec language et code', async () => {
    const runResult = {
      stdout: 'hi',
      stderr: '',
      exitCode: 0,
      signal: null,
      compileOutput: null,
      timedOut: false,
    };
    mockedApiFetch.mockResolvedValueOnce(res(runResult));
    const out = await runCode({ language: 'Python', code: 'print(1)' });
    const [url, init] = callArgs();
    expect(url).toBe('/exec/run');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({ language: 'Python', code: 'print(1)' });
    expect(out).toEqual(runResult);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(runCode({ code: '' })).rejects.toThrow("Échec de l'exécution du code");
  });

  it('429 (trop d’exécutions) → ExecutionBusyError', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(429));
    await expect(runCode({ code: '' })).rejects.toBeInstanceOf(ExecutionBusyError);
  });
});

// ── Quiz (écriture) ────────────────────────────────────────────────────────────

describe('createQuiz', () => {
  it('POST vers /api/courses/:id/quizzes et remappe via toQuiz', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(quizDetailResponse));
    const out = await createQuiz(9, { id: -1, title: 'Nouveau' } as never);
    const [url, init] = callArgs();
    expect(url).toBe('/api/courses/9/quizzes');
    expect(init?.method).toBe('POST');
    expect(out.id).toBe(5);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(createQuiz(9, {} as never)).rejects.toThrow('Échec création du quiz');
  });
});

describe('updateQuiz', () => {
  it('PUT vers /api/quizzes/:id et remappe via toQuiz', async () => {
    mockedApiFetch.mockResolvedValueOnce(res(quizDetailResponse));
    const out = await updateQuiz(5, { id: 5, title: 'M' } as never);
    const [url, init] = callArgs();
    expect(url).toBe('/api/quizzes/5');
    expect(init?.method).toBe('PUT');
    expect(out.id).toBe(5);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(updateQuiz(5, {} as never)).rejects.toThrow('Échec modification du quiz');
  });
});

describe('createQuiz / updateQuiz — refus métier (400, 413)', () => {
  const save = [
    ['createQuiz', () => createQuiz(9, {} as never), 'Échec création du quiz'],
    ['updateQuiz', () => updateQuiz(5, {} as never), 'Échec modification du quiz'],
  ] as const;

  it.each(save)('%s : texte brut → QuizSaveRejectedError portant ce texte', async (_n, call) => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 400,
      text: async () => ' Question 2 : un harnais dépasse 50000 caractères.\n',
    } as Response);
    const error = await call().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(QuizSaveRejectedError);
    expect((error as Error).message).toBe('Question 2 : un harnais dépasse 50000 caractères.');
  });

  it.each(save)('%s : 413 du gateway → QuizSaveRejectedError de raison tooLarge', async (_n, call) => {
    mockedApiFetch.mockResolvedValueOnce(errRes(413));
    const error = await call().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(QuizSaveRejectedError);
    expect((error as QuizSaveRejectedError).reason).toBe('tooLarge');
  });

  it.each(save)('%s : 503 marqué par core → raison checkUnavailable ; autre 503 → générique', async (_n, call, generic) => {
    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: new Headers({ 'X-Harness-Check': 'unavailable' }),
      text: async () => 'Impossible de vérifier les harnais',
    } as Response);
    const marked = await call().catch((e: unknown) => e);
    expect(marked).toBeInstanceOf(QuizSaveRejectedError);
    expect((marked as QuizSaveRejectedError).reason).toBe('checkUnavailable');

    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: new Headers({ 'X-Harness-Check': 'running' }),
      text: async () => 'La vérification continue',
    } as Response);
    const running = await call().catch((e: unknown) => e);
    expect((running as QuizSaveRejectedError).reason).toBe('checkRunning');

    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: new Headers({ 'X-Harness-Check': 'busy' }),
      text: async () => 'Un autre enregistrement',
    } as Response);
    const busy = await call().catch((e: unknown) => e);
    expect((busy as QuizSaveRejectedError).reason).toBe('checkBusy');

    mockedApiFetch.mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: new Headers(),
      text: async () => 'Service de permissions indisponible',
    } as Response);
    const other = await call().catch((e: unknown) => e);
    expect(other).not.toBeInstanceOf(QuizSaveRejectedError);
    expect((other as Error).message).toBe(generic);
  });

  it.each(save)('%s : JSON de Spring, corps vide ou illisible → erreur générique', async (_n, call, generic) => {
    for (const text of [async () => '{"status":400}', async () => '  ', async () => {
      throw new Error('flux coupé');
    }]) {
      mockedApiFetch.mockResolvedValueOnce({ ok: false, status: 400, text } as unknown as Response);
      const error = await call().catch((e: unknown) => e);
      expect(error).not.toBeInstanceOf(QuizSaveRejectedError);
      expect((error as Error).message).toBe(generic);
    }
  });
});

describe('deleteQuiz', () => {
  it('DELETE vers /api/quizzes/:id', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({}, { ok: true, status: 204 }));
    await deleteQuiz(5);
    const [url, init] = callArgs();
    expect(url).toBe('/api/quizzes/5');
    expect(init?.method).toBe('DELETE');
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(deleteQuiz(5)).rejects.toThrow('Échec suppression du quiz');
  });
});

describe('reorderQuizzes', () => {
  it('PATCH vers /reorder avec la liste d’ids', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({}, { ok: true, status: 204 }));
    await reorderQuizzes(9, [3, 1, 2]);
    const [url, init] = callArgs();
    expect(url).toBe('/api/courses/9/quizzes/reorder');
    expect(init?.method).toBe('PATCH');
    expect(JSON.parse(init?.body as string)).toEqual([3, 1, 2]);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(reorderQuizzes(9, [])).rejects.toThrow('Échec réordre des quiz');
  });
});

// ── Établissements (409 → DUPLICATE_DOMAIN) ────────────────────────────────────

describe('createEstablishment', () => {
  it('POST et renvoie l’établissement persisté', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({ id: 1, name: 'E', domainEmail: 'e.com' }));
    const out = await createEstablishment('E', 'e.com');
    const [url, init] = callArgs();
    expect(url).toBe('/api/establishments');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({ name: 'E', domainEmail: 'e.com' });
    expect(out).toEqual({ id: 1, name: 'E', domainEmail: 'e.com' });
  });

  it('throw DUPLICATE_DOMAIN sur 409', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(409));
    await expect(createEstablishment('E', 'e.com')).rejects.toThrow(DUPLICATE_DOMAIN);
  });

  it('throw générique sur autre erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(500));
    await expect(createEstablishment('E', 'e.com')).rejects.toThrow(
      "Échec de la création de l'établissement"
    );
  });
});

describe('updateEstablishment', () => {
  it('PATCH et renvoie l’établissement à jour', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({ id: 1, name: 'E2', domainEmail: 'e.com' }));
    const out = await updateEstablishment(1, { name: 'E2' });
    const [url, init] = callArgs();
    expect(url).toBe('/api/establishments/1');
    expect(init?.method).toBe('PATCH');
    expect(out.name).toBe('E2');
  });

  it('throw DUPLICATE_DOMAIN sur 409', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(409));
    await expect(updateEstablishment(1, { domainEmail: 'x' })).rejects.toThrow(DUPLICATE_DOMAIN);
  });

  it('throw générique sur autre erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(500));
    await expect(updateEstablishment(1, {})).rejects.toThrow(
      "Échec de la modification de l'établissement"
    );
  });
});

// ── Forum (mapping toForumPost) ────────────────────────────────────────────────

// ── Annonces ─────────────────────────────────────────────────────────────

describe('fetchAnnouncements', () => {
  const dto = {
    id: 4,
    content: '',
    createdAt: '2026-10-20T14:00:00Z',
    title: 'Examen',
    author: { id: 2 },
    color: 'red',
    expiresAt: '2026-11-05T04:59:59Z',
  };

  it('étudiant : sans includeExpired, et mappe couleur + expiration', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([dto]));
    const out = await fetchAnnouncements(11);
    expect(callArgs()[0]).toBe('/api/forums/11/posts?limit=20');
    expect(out[0]).toMatchObject({ id: 4, title: 'Examen', color: 'red', expiresAt: dto.expiresAt });
  });

  it('personnel : demande aussi les annonces expirées', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([{ ...dto, color: null, expiresAt: null }]));
    const out = await fetchAnnouncements(11, true);
    expect(callArgs()[0]).toBe('/api/forums/11/posts?limit=20&includeExpired=true');
    expect(out[0].color).toBeUndefined();
    expect(out[0].expiresAt).toBeUndefined();
  });

  it('page suivante : curseur `before` = id de la dernière annonce affichée', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([]));
    await fetchAnnouncements(11, false, 4);
    expect(callArgs()[0]).toBe('/api/forums/11/posts?limit=20&before=4');
  });

  it('erreur HTTP → throw', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(403));
    await expect(fetchAnnouncements(11)).rejects.toThrow();
  });
});

describe('createAnnouncement', () => {
  const draft = { title: 'Labo', content: '', color: 'green', expiresAt: null };

  it('POST /api/forums/posts avec titre, texte, couleur et expiration', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res({ id: 9, content: '', createdAt: 'x', title: 'Labo', author: { id: 2 }, color: 'green' })
    );
    const out = await createAnnouncement(11, draft);
    const [url, init] = callArgs();
    expect(url).toBe('/api/forums/posts');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({ forumId: 11, parentPostId: null, ...draft });
    expect(out).toMatchObject({ id: 9, color: 'green' });
  });

  it('refus (ex. étudiant → 403) → throw', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(403));
    await expect(createAnnouncement(11, draft)).rejects.toThrow();
  });
});

describe('updateAnnouncement', () => {
  const draft = { title: 'Labo', content: 'x', color: 'red', expiresAt: null };

  it('PATCH : « jamais » envoyé explicitement par clearExpiresAt', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({}));
    await updateAnnouncement(11, 40, draft);
    const [url, init] = callArgs();
    expect(url).toBe('/api/forums/11/posts/40');
    expect(init?.method).toBe('PATCH');
    expect(JSON.parse(init?.body as string)).toEqual({ ...draft, clearExpiresAt: true });
  });

  it('PATCH : une date d’expiration ne retire rien', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({}));
    await updateAnnouncement(11, 40, { ...draft, expiresAt: '2026-12-01T04:59:59.000Z' });
    expect(JSON.parse(callArgs()[1]?.body as string)).toMatchObject({
      expiresAt: '2026-12-01T04:59:59.000Z',
      clearExpiresAt: false,
    });
  });

  it('refus → throw', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes(403));
    await expect(updateAnnouncement(11, 40, draft)).rejects.toThrow();
  });
});

describe('fetchThreads', () => {
  it('mappe PostVoteUserDTO → ForumPost (vote propre + othersVoteTotal)', async () => {
    localStorage.setItem('moodit_user_id', '7');
    mockedApiFetch.mockResolvedValueOnce(
      res([
        {
          id: 1,
          content: 'c',
          createdAt: '2026-01-01',
          title: 'T',
          isPinned: false,
          author: { id: 9 },
          userVoteValue: 1,
          voteTotalValue: 5,
          childrenCount: 2,
        },
      ])
    );
    const out = await fetchThreads(4);
    expect(callArgs()[0]).toBe('/api/forums/4/posts?limit=20');
    expect(out[0]).toEqual({
      id: 1,
      content: 'c',
      createdAt: '2026-01-01',
      title: 'T',
      isPinned: false,
      author: { id: 9 },
      votes: [{ userId: 7, value: 1 }],
      othersVoteTotal: 4,
      replyCount: 2,
      replies: undefined,
    });
  });

  it('ajoute le paramètre before quand fourni', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([]));
    await fetchThreads(4, 99, 10);
    expect(callArgs()[0]).toBe('/api/forums/4/posts?limit=10&before=99');
  });

  it('vote propre nul → votes vide et othersVoteTotal = total', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res([
        {
          id: 2,
          content: 'c',
          createdAt: '2026-01-01',
          isPinned: false,
          author: { id: 9 },
          voteTotalValue: 3,
          childrenCount: 0,
        },
      ])
    );
    const out = await fetchThreads(4);
    expect(out[0].votes).toEqual([]);
    expect(out[0].othersVoteTotal).toBe(3);
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchThreads(4)).rejects.toThrow('Échec chargement des sujets');
  });
});

describe('fetchReplies', () => {
  it('appelle l’endpoint dédié /replies', async () => {
    mockedApiFetch.mockResolvedValueOnce(res([]));
    await fetchReplies(4, 1);
    expect(callArgs()[0]).toBe('/api/forums/4/posts/1/replies');
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(fetchReplies(4, 1)).rejects.toThrow('Échec chargement des réponses');
  });
});

describe('votePost', () => {
  it('POST le vote avec la direction brute', async () => {
    mockedApiFetch.mockResolvedValueOnce(res({}, { ok: true, status: 204 }));
    await votePost(4, 1, -1);
    const [url, init] = callArgs();
    expect(url).toBe('/api/forums/posts/votes');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({ forumId: 4, postId: 1, voteValue: -1 });
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(votePost(4, 1, 1)).rejects.toThrow('Échec du vote');
  });
});

describe('sendMessage', () => {
  it('POST et reporte le clientMessageId dans le message renvoyé', async () => {
    mockedApiFetch.mockResolvedValueOnce(
      res({
        id: 77,
        content: 'salut',
        createdAt: '2026-01-01',
        author: { id: 7 },
        postParentId: null,
      })
    );
    const out = await sendMessage(4, 'salut', null, 'cid-1');
    const [url, init] = callArgs();
    expect(url).toBe('/api/forums/messages');
    expect(init?.method).toBe('POST');
    expect(JSON.parse(init?.body as string)).toEqual({
      forumId: 4,
      parentPostId: null,
      content: 'salut',
      clientMessageId: 'cid-1',
    });
    expect(out).toEqual({
      id: 77,
      content: 'salut',
      createdAt: '2026-01-01',
      author: { id: 7 },
      postParentId: null,
      clientMsgId: 'cid-1',
    });
  });

  it('throw quand la réponse est en erreur', async () => {
    mockedApiFetch.mockResolvedValueOnce(errRes());
    await expect(sendMessage(4, 'x', null, 'cid')).rejects.toThrow("Échec de l'envoi du message");
  });
});
