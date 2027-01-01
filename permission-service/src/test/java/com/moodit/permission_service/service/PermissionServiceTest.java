package com.moodit.permission_service.service;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.lenient;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

import com.moodit.permission_service.model.ForumAccess;
import com.moodit.permission_service.model.Role;
import com.moodit.permission_service.model.RoleNames;
import com.moodit.permission_service.model.User;
import com.moodit.permission_service.repository.UserRepository;
import java.util.HashSet;
import java.util.Optional;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import tools.jackson.databind.ObjectMapper;

/**
 * Moteur d'autorisation REST (PermissionService.isAllowed) : on vérifie allow/deny par règle,
 * le default-allow sur route non listée, et le fail-closed sur identité inconnue. Repositories /
 * MembershipService mockés ; ObjectMapper réel (pour parser le body des règles POST).
 */
@ExtendWith(MockitoExtension.class)
class PermissionServiceTest {

  @Mock private UserRepository userRepository;
  @Mock private MembershipService membershipService;

  private PermissionService service() {
    return new PermissionService(userRepository, membershipService, new ObjectMapper());
  }

  private static final String EMAIL = "u@test";

  private User user(int id, String... roleNames) {
    User u = new User();
    u.setId(id);
    u.setEmail(EMAIL);
    Set<Role> roles = new HashSet<>();
    for (String n : roleNames) {
      Role r = new Role();
      r.setName(n);
      roles.add(r);
    }
    u.setRoles(roles);
    return u;
  }

  private void loggedIn(User u) {
    when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.of(u));
  }

  // ── Gestion de contenu quiz (GET /courses/{id}/quizzes/manage) ─────────────────────

  @Test
  void quizManage_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN)); // rôle GLOBAL → court-circuite la BD
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/manage", "GET", null)).isTrue();
  }

  @Test
  void quizManage_student_denied() {
    loggedIn(user(5)); // aucun rôle
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/manage", "GET", null)).isFalse();
  }

  @Test
  void quizManage_programTeacher_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/manage", "GET", null)).isTrue();
  }

  // ── Réordonnancement des quiz (PATCH /courses/{id}/quizzes/reorder) ────────────────
  // Même politique que la gestion de contenu : Administrateur/Gardien GLOBAL (User_Role) OU
  // Administrateur/Enseignant DU PROGRAMME du cours (User_Program_Role). Un étudiant est refusé.

  @Test
  void quizReorder_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN)); // rôle GLOBAL → court-circuite la BD
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/reorder", "PATCH", "[3,1,2]"))
        .isTrue();
  }

  @Test
  void quizReorder_globalGuardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN)); // rôle GLOBAL → court-circuite la BD
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/reorder", "PATCH", "[3,1,2]"))
        .isTrue();
  }

  @Test
  void quizReorder_programTeacher_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/reorder", "PATCH", "[3,1,2]"))
        .isTrue();
  }

  @Test
  void quizReorder_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/reorder", "PATCH", "[3,1,2]"))
        .isTrue();
  }

  @Test
  void quizReorder_student_denied() {
    loggedIn(user(5)); // ni gestionnaire global, ni rôle dans le programme du cours
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/reorder", "PATCH", "[3,1,2]"))
        .isFalse();
  }

  // ── Liste étudiant (GET /courses/{id}/quizzes) : appartenance requise ──────────────

  @Test
  void studentQuizList_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessCourse(5, 1)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes", "GET", null)).isTrue();
  }

  @Test
  void studentQuizList_notSubscribedButGlobalAdmin_allowed() {
    // Gestionnaire (admin global) NON abonné : garde l'accès à la liste publiée (garde-fou
    // canAccessCourse || canManageCourseContent).
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.canAccessCourse(5, 1)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes", "GET", null)).isTrue();
  }

  @Test
  void studentQuizList_notSubscribedNorManager_denied() {
    loggedIn(user(5)); // ni abonné, ni gestionnaire
    when(membershipService.canAccessCourse(5, 1)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes", "GET", null)).isFalse();
  }

  // ── Changement de rôle PROGRAMME (POST /roles/change, programId dans le body) ───────

  @Test
  void rolesChange_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7}")).isTrue();
  }

  @Test
  void rolesChange_nonManager_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7}")).isFalse();
  }

  // Le rôle attribué dans un programme doit être Enseignant ou Administrateur : le Gardien est un
  // rôle de plateforme, jamais attribuable dans un programme, pour personne (même un admin global).

  @Test
  void rolesChange_programAdminAssignsGuardian_denied() {
    loggedIn(user(5));
    when(membershipService.roleName(3)).thenReturn(RoleNames.GUARDIAN);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7,\"roleId\":3}"))
        .isFalse();
  }

  @Test
  void rolesChange_globalAdminAssignsGuardian_denied() {
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.roleName(3)).thenReturn(RoleNames.GUARDIAN);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7,\"roleId\":3}"))
        .isFalse();
  }

  @Test
  void rolesChange_programAdminAssignsTeacher_allowed() {
    loggedIn(user(5));
    when(membershipService.roleName(1)).thenReturn(RoleNames.TEACHER);
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7,\"roleId\":1}"))
        .isTrue();
  }

  @Test
  void rolesChange_unknownRole_denied() {
    loggedIn(user(5));
    when(membershipService.roleName(99)).thenReturn(null);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/roles/change", "POST", "{\"programId\":7,\"roleId\":99}"))
        .isFalse();
  }

  // ── Changement de rôle GLOBAL (POST /roles/global/change) ───────────────────────────
  // AJOUT (type=assign) selon le rôle ciblé : Gardien → Gardien ET Admin ; Admin → Admin seul.
  // RETRAIT (type=unassign) : Gardien UNIQUEMENT, quel que soit le rôle. Body : type + roleId ;
  // le prédicat résout le nom du rôle via membershipService.roleName.

  @Test
  void rolesGlobalChange_guardianAssignsGuardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    when(membershipService.roleName(1)).thenReturn(RoleNames.GUARDIAN);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":1}"))
        .isTrue();
  }

  @Test
  void rolesGlobalChange_guardianAssignsAdmin_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    when(membershipService.roleName(2)).thenReturn(RoleNames.ADMIN);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":2}"))
        .isTrue();
  }

  @Test
  void rolesGlobalChange_adminAssignsAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.roleName(2)).thenReturn(RoleNames.ADMIN);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":2}"))
        .isTrue();
  }

  @Test
  void rolesGlobalChange_adminAssignsGuardian_denied() {
    // Un Admin ne peut PAS assigner un Gardien.
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.roleName(1)).thenReturn(RoleNames.GUARDIAN);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":1}"))
        .isFalse();
  }

  @Test
  void rolesGlobalChange_student_denied() {
    loggedIn(user(5)); // aucun rôle global
    when(membershipService.roleName(2)).thenReturn(RoleNames.ADMIN);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":2}"))
        .isFalse();
  }

  @Test
  void rolesGlobalChange_assignMissingRoleId_denied() {
    loggedIn(user(5, RoleNames.GUARDIAN)); // même un gardien : sans roleId, refus (fail-closed)
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/change", "POST", "{\"type\":\"assign\"}"))
        .isFalse();
  }

  @Test
  void rolesGlobalChange_assignUnknownRole_denied() {
    // roleId inexistant (roleName null) → ni Gardien ni Admin → refus.
    loggedIn(user(5, RoleNames.GUARDIAN));
    when(membershipService.roleName(99)).thenReturn(null);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"assign\",\"roleId\":99}"))
        .isFalse();
  }

  @Test
  void rolesGlobalChange_unassignByGuardian_allowed() {
    // Retrait d'un rôle global : Gardien autorisé (le roleName n'est même pas consulté).
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"unassign\",\"roleId\":2}"))
        .isTrue();
  }

  @Test
  void rolesGlobalChange_unassignByAdmin_denied() {
    // Un Admin ne peut PAS retirer un rôle global (même un rôle Admin) : Gardien seul.
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/roles/global/change",
                    "POST",
                    "{\"type\":\"unassign\",\"roleId\":2}"))
        .isFalse();
  }

  @Test
  void rolesGlobalChange_unknownType_denied() {
    // type absent/inconnu → refus (fail-closed), même pour un gardien.
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/change", "POST", "{\"roleId\":2}"))
        .isFalse();
  }

  // ── Liste des usagers à rôle global (GET /roles/global/users) : Gardien OU Admin ─────

  @Test
  void rolesGlobalUsers_guardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/users", "GET", null)).isTrue();
  }

  @Test
  void rolesGlobalUsers_admin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/users", "GET", null)).isTrue();
  }

  @Test
  void rolesGlobalUsers_student_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/users", "GET", null)).isFalse();
  }

  // ── Liste des rôles attribuables (GET /roles?scope=...) : permission SELON le scope ─────
  // Le scope vient de la QUERY STRING (transmise par le gateway, 5e argument d'isAllowed).

  @Test
  void rolesList_scopeGlobal_globalRoleHolder_allowed() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(true); // Admin OU Gardien global
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=global")).isTrue();
  }

  @Test
  void rolesList_scopeGlobal_noGlobalRole_denied() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=global")).isFalse();
  }

  @Test
  void rolesList_scopeProgram_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(false);
    when(membershipService.hasRoleInAnyProgram(5, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=program")).isTrue();
  }

  @Test
  void rolesList_scopeProgram_globalRoleHolder_allowed() {
    loggedIn(user(5));
    // Rôle global : court-circuite le test « admin d'un programme » (|| paresseux).
    when(membershipService.hasGlobalRole(5)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=program")).isTrue();
  }

  @Test
  void rolesList_scopeProgram_neither_denied() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(false);
    when(membershipService.hasRoleInAnyProgram(5, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=program")).isFalse();
  }

  @Test
  void rolesList_unknownOrMissingScope_denied() {
    // Scope inconnu OU absent → refus (fail-closed), sans consulter aucun prédicat d'appartenance
    // (même un gardien est refusé : ce n'est pas une route valide sans scope reconnu).
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=banana")).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, null)).isFalse();
  }

  // ── Forums : appartenance (lecture) et propriété (édition/suppression) ──────────────

  @Test
  void forumThreads_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts", "GET", null)).isTrue();
  }

  @Test
  void forumThreads_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts", "GET", null)).isFalse();
  }

  @Test
  void forumReplies_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40/replies", "GET", null)).isTrue();
  }

  @Test
  void channelMessages_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/messages", "GET", null)).isFalse();
  }

  @Test
  void sendMessage_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.forumAccess(5, 9)).thenReturn(ForumAccess.READ);
    assertThat(service().isAllowed(EMAIL, "/api/forums/messages", "POST", "{\"forumId\":9}"))
        .isTrue();
  }

  @Test
  void editPost_author_allowed() {
    loggedIn(user(5));
    when(membershipService.isPostAuthor(5, 40)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "PATCH", "{}")).isTrue();
  }

  @Test
  void deletePost_nonAuthor_denied() {
    loggedIn(user(5));
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isFalse();
  }

  // ── Forums d'un cours (liste) + structure (sections) ────────────────────────────────

  @Test
  void courseForums_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessCourse(5, 1)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/forums", "GET", null)).isTrue();
  }

  @Test
  void courseForums_managerNotSubscribed_allowed() {
    loggedIn(user(5, RoleNames.ADMIN)); // gestionnaire global, non abonné
    when(membershipService.canAccessCourse(5, 1)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/forums", "GET", null)).isTrue();
  }

  @Test
  void courseForums_neither_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessCourse(5, 1)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/forums", "GET", null)).isFalse();
  }

  @Test
  void changeSection_programTeacher_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/sections", "PATCH", "{}")).isTrue();
  }

  @Test
  void changeSection_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/sections", "PATCH", "{}")).isFalse();
  }

  // ── Inscription à des cours (self + abonné) & désabonnement d'un programme (self) ────

  @Test
  void joinCourses_selfSubscribedAndCoursesInProgram_allowed() {
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(11, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[10,11],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_selfAsString_allowed() {
    // RÉGRESSION : id envoyé en chaîne "5" par le front (localStorage).
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":\"5\",\"courseIds\":[10],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_courseIdsAsStrings_allowed() {
    // RÉGRESSION : courseIds envoyés en chaînes ("10","11") par le front → longArrayField
    // doit les coercer (comme le scalaire id), sinon ils seraient silencieusement ignorés.
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(11, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[\"10\",\"11\"],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_mixedNumericAndStringCourseIds_allowed() {
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(11, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[10,\"11\"],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_nonNumericCourseIdSilentlyDropped() {
    // Un élément non numérique ("x") est IGNORÉ (comme un élément non convertible) : il ne
    // devient pas un id fantôme qui refuserait à tort. Reste [10] à valider → autorisé.
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[10,\"x\"],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_courseNotInProgram_denied() {
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(10, 3)).thenReturn(true);
    when(membershipService.isCourseInProgram(99, 3)).thenReturn(false); // cours d'un autre programme
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[10,99],\"programId\":3}"))
        .isFalse();
  }

  @Test
  void joinCourses_emptyCourseIds_allowed() {
    // Sync à zéro cours (désinscription de tous ceux du programme) : autorisé si soi + abonné.
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(true);
    assertThat(
            service()
                .isAllowed(
                    EMAIL,
                    "/api/courses/users",
                    "POST",
                    "{\"id\":5,\"courseIds\":[],\"programId\":3}"))
        .isTrue();
  }

  @Test
  void joinCourses_otherUser_denied() {
    loggedIn(user(5)); // connecté = 5, mais le body vise l'usager 9
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/courses/users", "POST", "{\"id\":9,\"programId\":3}"))
        .isFalse();
  }

  @Test
  void joinCourses_selfButNotSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.isSubscribedToProgram(5, 3)).thenReturn(false);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/courses/users", "POST", "{\"id\":5,\"programId\":3}"))
        .isFalse();
  }

  @Test
  void leaveProgram_self_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/programs/3/users/5", "DELETE", null)).isTrue();
  }

  @Test
  void leaveProgram_otherUser_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/programs/3/users/9", "DELETE", null)).isFalse();
  }

  // ── Gestion des établissements : Gardien uniquement ─────────────────────────────────

  @Test
  void createEstablishment_guardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/establishments", "POST", "{}")).isTrue();
  }

  @Test
  void createEstablishment_generalAdmin_denied() {
    loggedIn(user(5, RoleNames.ADMIN)); // admin général ≠ gardien
    assertThat(service().isAllowed(EMAIL, "/api/establishments", "POST", "{}")).isFalse();
  }

  @Test
  void updateEstablishment_nonGuardian_denied() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/establishments/3", "PATCH", "{}")).isFalse();
  }

  @Test
  void deleteEstablishment_guardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/establishments/3", "DELETE", null)).isTrue();
  }

  @Test
  void listEstablishments_openToAnyAuthenticated() {
    // Lecture ouverte à tout compte authentifié, par une règle explicite (#111).
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/establishments", "GET", null)).isTrue();
  }

  // ── Modifier un programme (PATCH /programs/{id}) : admin/gardien global OU admin du programme ──

  @Test
  void updateProgram_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "PATCH", "{}")).isTrue();
  }

  @Test
  void updateProgram_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "PATCH", "{}")).isTrue();
  }

  @Test
  void updateProgram_programTeacher_denied() {
    // Enseignant du programme : PAS autorisé à modifier le programme.
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "PATCH", "{}")).isFalse();
  }

  // ── Régression du bug "Administration" : membres d'un programme (GET /programs/{id}/users) ──

  @Test
  void programUsers_programAdmin_allowed() {
    // Avant le fix, le prédicat testait le rôle "Administration" (inexistant) → un admin de
    // programme prenait un 403. On vérifie qu'il est bien autorisé désormais.
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 3, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/programs/3/users", "GET", null)).isTrue();
  }

  // ── Comportement du moteur ─────────────────────────────────────────────────────────

  @Test
  void noMatchingRule_defaultDeny_withoutLoadingUser() {
    // Aucune règle → refusé SANS charger le user (zéro requête BD), lecture comprise (#111).
    assertThat(service().isAllowed(EMAIL, "/api/unlisted/route", "GET", null)).isFalse();
    verifyNoInteractions(userRepository);
  }

  @Test
  void matchedRule_unknownUser_denied() {
    // Route restreinte + identité introuvable → refus (fail-closed).
    when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.empty());
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/quizzes/manage", "GET", null)).isFalse();
  }

  @Test
  void nullEmailOrPath_denied() {
    // Garde d'entrée : on ne cherche même pas de règle.
    lenient().when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.of(user(5)));
    PermissionService s = service();
    assertThat(s.isAllowed(null, "/api/courses/1/quizzes/manage", "GET", null)).isFalse();
    assertThat(s.isAllowed(EMAIL, null, "GET", null)).isFalse();
  }

  @Test
  void nullMethod_denied() {
    assertThat(service().isAllowed(EMAIL, "/api/roles", null, null, "scope=global")).isFalse();
  }

  // ═══════════════════════════════════════════════════════════════════════════════════
  //  CAS LIMITES EXHAUSTIFS — validation des ids, court-circuits, parsing query, verbes.
  // ═══════════════════════════════════════════════════════════════════════════════════

  // ── /roles?scope : parsing query & fail-closed ─────────────────────────────────────

  @Test
  void rolesList_unknownUser_denied() {
    // Route restreinte + identité introuvable → refus, sans consulter les prédicats.
    when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.empty());
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "scope=global")).isFalse();
  }

  @Test
  void rolesList_scopeGlobal_extraQueryParams_allowed() {
    // Le parseur isole `scope` parmi d'autres paramètres (ordre indifférent).
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "foo=bar&scope=global&x=1"))
        .isTrue();
  }

  @Test
  void rolesList_scopeProgram_paramBeforeScope_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5)).thenReturn(false);
    when(membershipService.hasRoleInAnyProgram(5, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "x=1&scope=program")).isTrue();
  }

  @Test
  void rolesList_emptyQueryString_denied() {
    // Query vide (aucun scope) → refus, même pour un gardien.
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/roles", "GET", null, "")).isFalse();
  }

  @Test
  void writeNoRule_defaultDeny() {
    // Écriture (POST) sans règle → default-DENY (fail-closed), sans charger le user.
    assertThat(service().isAllowed(EMAIL, "/api/roles", "POST", "{}", "scope=global")).isFalse();
    verifyNoInteractions(userRepository);
  }

  // ── Forums : lecture (appartenance) — variantes non couvertes + ids invalides ───────

  @Test
  void forumReplies_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40/replies", "GET", null)).isFalse();
  }

  @Test
  void channelMessages_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/messages", "GET", null)).isTrue();
  }

  @Test
  void forumThreads_nonNumericForumId_denied() {
    // {forumId} matche « abc » mais longVar → -1 → refus sans requête d'appartenance.
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/forums/abc/posts", "GET", null)).isFalse();
  }

  @Test
  void writeWrongMethod_defaultDeny() {
    // PUT /forums/{id}/posts n'est gardé par aucune règle → default-DENY (écriture, sans user).
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts", "PUT", null)).isFalse();
    verifyNoInteractions(userRepository);
  }

  @Test
  void readNoRule_defaultDeny() {
    // #111 : une lecture (GET) sans règle est REFUSÉE (403), sans charger le user. Une route de
    // lecture ajoutée sans règle n'est donc plus servie à tout compte authentifié.
    assertThat(service().isAllowed(EMAIL, "/api/whatever/catalog", "GET", null)).isFalse();
    verifyNoInteractions(userRepository);
  }

  // ── Lectures volontairement ouvertes (règle explicite depuis le default-deny, #111) ─────

  @ParameterizedTest
  @ValueSource(
      strings = {
        "/api/me",
        "/api/languages",
        "/api/question-types",
        "/api/programs",
        "/api/programs/7",
        "/api/programs/7/courses",
        "/api/programs/7/courses/3",
        "/api/establishments",
        "/api/establishments/2/programs",
        "/api/establishments/2/manageable-programs",
        "/api/courses/3"
      })
  void openReads_allowedForAnyAuthenticatedUser(String path) {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, path, "GET", null)).isTrue();
  }

  @Test
  void openRead_unknownUser_denied() {
    // Une règle s'applique : l'identité est chargée, et une identité inconnue est refusée.
    when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.empty());
    assertThat(service().isAllowed(EMAIL, "/api/languages", "GET", null)).isFalse();
  }

  // ── Mutations volontairement ouvertes (règle explicite depuis le default-deny) ───────

  @Test
  void updateMe_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/me", "PATCH", "{}")).isTrue();
  }

  @Test
  void updateMeSettings_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/me/settings", "PUT", "{}")).isTrue();
  }

  @Test
  void execRun_anyAuthenticated_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/exec/run", "POST", "{}")).isTrue();
  }

  @Test
  void execEvaluate_teacher_allowed() {
    // « Tester » de l'éditeur de quiz : réservé à ceux qui éditent des quiz — un appel y lance
    // un conteneur de notation avec du code et des harnais fournis par l'appelant (#116).
    loggedIn(user(5));
    when(membershipService.hasRoleInAnyProgram(5L, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/exec/evaluate", "POST", "{}")).isTrue();
  }

  @Test
  void execEvaluate_programAdmin_allowed() {
    // Un admin de programme édite des quiz (canManageQuizContent), donc son « Tester » doit
    // passer. Cette branche de la règle n'était couverte par aucun test : retirer le
    // `hasRoleInAnyProgram(ADMIN)` ne faisait rougir personne, et une régression lui aurait
    // retiré le bouton en silence (403), PIT ne tournant que la nuit et sur main.
    loggedIn(user(5));
    // TEACHER est stubbe EXPLICITEMENT a false : en STRICT_STUBS, un appel non couvert sur
    // une methode qui porte d'autres stubs leve PotentialStubbingProblem, que isAllowed
    // avale en fail-closed — le test echouait alors sans jamais evaluer la branche ADMIN.
    when(membershipService.hasRoleInAnyProgram(5L, RoleNames.TEACHER)).thenReturn(false);
    when(membershipService.hasRoleInAnyProgram(5L, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/exec/evaluate", "POST", "{}")).isTrue();
  }

  @Test
  void execEvaluate_student_denied() {
    // Un étudiant passe par « Exécuter » (/exec/run) et par la soumission de quiz, jamais ici.
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/exec/evaluate", "POST", "{}")).isFalse();
  }

  @Test
  // hasGlobalRole = au moins un rôle global, quel qu'il soit (Admin ou Gardien).
  void execEvaluate_anyGlobalRole_allowed() {
    loggedIn(user(5));
    when(membershipService.hasGlobalRole(5L)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/exec/evaluate", "POST", "{}")).isTrue();
  }

  @Test
  void execRun_unknownUser_denied() {
    // Même une mutation « ouverte » exige une identité connue (fail-closed).
    when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.empty());
    assertThat(service().isAllowed(EMAIL, "/exec/run", "POST", "{}")).isFalse();
  }

  // ── Forums : envoi de message (forumId dans le body) ────────────────────────────────

  @Test
  void sendMessage_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.forumAccess(5, 9)).thenReturn(ForumAccess.NONE);
    assertThat(service().isAllowed(EMAIL, "/api/forums/messages", "POST", "{\"forumId\":9}"))
        .isFalse();
  }

  @Test
  void sendMessage_missingForumId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/forums/messages", "POST", "{}")).isFalse();
  }

  @Test
  void sendMessage_forumIdZero_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/forums/messages", "POST", "{\"forumId\":0}"))
        .isFalse();
  }

  // ── Canal d'annonces : seul le personnel du cours publie ──────────────────────

  private static final String ANNOUNCEMENT = "{\"forumId\":11,\"title\":\"Examen\",\"color\":\"red\"}";

  private void subscribedToAnnouncements(int userId) {
    when(membershipService.forumAccess(userId, 11)).thenReturn(ForumAccess.ANNOUNCEMENT);
  }

  @Test
  void announcement_student_cannotPost() {
    loggedIn(user(5)); // abonné, aucun rôle
    subscribedToAnnouncements(5);
    assertThat(service().isAllowed(EMAIL, "/api/forums/posts", "POST", ANNOUNCEMENT)).isFalse();
  }

  @Test
  void announcement_student_cannotReplyAsMessage() {
    loggedIn(user(5));
    subscribedToAnnouncements(5);
    assertThat(service().isAllowed(EMAIL, "/api/forums/messages", "POST", ANNOUNCEMENT)).isFalse();
  }

  @Test
  void announcement_student_cannotVote() {
    loggedIn(user(5));
    subscribedToAnnouncements(5);
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/forums/posts/votes", "POST", "{\"forumId\":11,\"postId\":1}"))
        .isFalse();
  }

  @Test
  void announcement_courseTeacher_canPost() {
    loggedIn(user(5));
    subscribedToAnnouncements(5);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/posts", "POST", ANNOUNCEMENT)).isTrue();
  }

  @Test
  void announcement_courseAdmin_canPost() {
    loggedIn(user(5));
    subscribedToAnnouncements(5);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/posts", "POST", ANNOUNCEMENT)).isTrue();
  }

  @Test
  void announcement_globalAdmin_canPost() {
    loggedIn(user(5, RoleNames.ADMIN));
    subscribedToAnnouncements(5);
    assertThat(service().isAllowed(EMAIL, "/api/forums/posts", "POST", ANNOUNCEMENT)).isTrue();
  }

  @Test
  void announcement_notSubscribed_teacherElsewhere_denied() {
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.forumAccess(5, 11)).thenReturn(ForumAccess.NONE);
    assertThat(service().isAllowed(EMAIL, "/api/forums/posts", "POST", ANNOUNCEMENT)).isFalse();
  }

  @Test
  void announcements_includeExpired_onlyAbsentOrFalseForStudents() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 11)).thenReturn(true);
    // Spring convertit aussi `1`, `yes`, `on`, `TRUE`... en vrai : seule l'absence ou `false` passe.
    for (String value : new String[] {"true", "TRUE", "1", "yes", "on", "x", ""}) {
      assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "includeExpired=" + value))
          .as("includeExpired=%s", value)
          .isFalse();
    }
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "includeExpired=false")).isTrue();
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, null)).isTrue();
  }

  @Test
  void expiredAnnouncement_byId_studentDenied_staffAllowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 11)).thenReturn(true);
    when(membershipService.isExpiredAnnouncement(40)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "GET", null)).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40/replies", "GET", null)).isFalse();

    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "GET", null)).isTrue();
  }

  @Test
  void post_byId_notExpiredAnnouncement_memberAllowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    when(membershipService.isExpiredAnnouncement(40)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "GET", null)).isTrue();
  }

  @Test
  void announcement_authorNoLongerStaff_cannotDeleteOrEdit() {
    loggedIn(user(5)); // auteur de l'annonce, mais plus aucun rôle dans le cours
    lenient().when(membershipService.isPostAuthor(5, 40)).thenReturn(true);
    when(membershipService.isAnnouncementForum(11)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "DELETE", null)).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "PATCH", "{}")).isFalse();
  }

  @Test
  void announcement_teacher_deletesAnyAnnouncement() {
    loggedIn(user(5)); // pas l'auteur
    when(membershipService.isAnnouncementForum(11)).thenReturn(true);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "DELETE", null)).isTrue();
  }

  @Test
  void announcement_teacher_editsAnyAnnouncement() {
    loggedIn(user(5)); // pas l'auteur
    when(membershipService.isAnnouncementForum(11)).thenReturn(true);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts/40", "PATCH", "{}")).isTrue();
  }

  @Test
  void ordinaryPost_editStillAuthorOnly() {
    loggedIn(user(5, RoleNames.ADMIN)); // admin global, mais pas l'auteur
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "PATCH", "{}")).isFalse();
  }

  @Test
  void announcements_student_readsUnexpiredOnly() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 11)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "limit=20")).isTrue();
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "includeExpired=true"))
        .isFalse();
  }

  @Test
  void announcements_teacher_readsExpired() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 11)).thenReturn(true);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 11, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "includeExpired=true"))
        .isTrue();
  }

  @Test
  void announcements_expired_notSubscribed_denied() {
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.canAccessForum(5, 11)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/11/posts", "GET", null, "includeExpired=true"))
        .isFalse();
  }

  // ── Forums : édition/suppression (auteur) — l'autre moitié des combinaisons ──────────

  @Test
  void deletePost_author_allowed() {
    loggedIn(user(5));
    when(membershipService.isPostAuthor(5, 40)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isTrue();
  }

  // ── Forums : MODÉRATION de la suppression (gardien / admin), pas l'auteur ────────────

  @Test
  void deletePost_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN)); // rôle GLOBAL → court-circuite l'auteur et la BD
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isTrue();
  }

  @Test
  void deletePost_globalGuardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isTrue();
  }

  @Test
  void deletePost_programAdminOfForumCourse_allowed() {
    loggedIn(user(5)); // pas l'auteur, pas de rôle global
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    // Administrateur DU programme du cours du forum (forumId 9) → modérateur.
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isTrue();
  }

  @Test
  void deletePost_teacherOfForumCourse_denied() {
    loggedIn(user(5)); // enseignant du cours mais PAS modérateur (choix produit)
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isFalse();
  }

  @Test
  void deletePost_programAdminOfOtherProgram_denied() {
    // Administrateur d'un AUTRE programme (pas celui du cours du forum 9) : pas de rôle GLOBAL,
    // et hasRoleInForumCourse renvoie false car la chaîne forum→cours→programme→admin ne matche
    // PAS son périmètre. Un admin de programme ne modère QUE ses propres programmes.
    loggedIn(user(5)); // aucun rôle global
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "DELETE", null)).isFalse();
  }

  @Test
  void deletePost_moderator_cannotEdit() {
    // Un modérateur (admin global) peut SUPPRIMER mais PAS ÉDITER le message d'autrui.
    loggedIn(user(5, RoleNames.ADMIN));
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "PATCH", "{}")).isFalse();
  }

  @Test
  void editPost_nonAuthor_denied() {
    loggedIn(user(5));
    when(membershipService.isPostAuthor(5, 40)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "PATCH", "{}")).isFalse();
  }

  @Test
  void editPost_nonNumericPostId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/abc", "PATCH", "{}")).isFalse();
  }

  // ── Forums d'un cours + sections : rôles manquants et id invalide ───────────────────

  @Test
  void courseForums_invalidCourseId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/courses/abc/forums", "GET", null)).isFalse();
  }

  @Test
  void changeSection_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN)); // rôle global → court-circuite la BD
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/sections", "PATCH", "{}")).isTrue();
  }

  @Test
  void changeSection_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/sections", "PATCH", "{}")).isTrue();
  }

  @Test
  void changeSection_invalidCourseId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/courses/abc/sections", "PATCH", "{}")).isFalse();
  }

  // ── joinCourses : ids manquants / nuls dans le body ─────────────────────────────────

  @Test
  void joinCourses_missingProgramId_denied() {
    loggedIn(user(5)); // body.id == soi, mais aucun programId
    assertThat(service().isAllowed(EMAIL, "/api/courses/users", "POST", "{\"id\":5}")).isFalse();
  }

  @Test
  void joinCourses_missingId_denied() {
    loggedIn(user(5)); // aucun id → n'est pas « soi » → refus avant tout appel d'appartenance
    assertThat(service().isAllowed(EMAIL, "/api/courses/users", "POST", "{\"programId\":3}"))
        .isFalse();
  }

  @Test
  void joinCourses_programIdZero_denied() {
    loggedIn(user(5));
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/courses/users", "POST", "{\"id\":5,\"programId\":0}"))
        .isFalse();
  }

  // ── leaveProgram : userId non numérique ─────────────────────────────────────────────

  @Test
  void leaveProgram_nonNumericUserId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/programs/3/users/abc", "DELETE", null)).isFalse();
  }

  // ═══════════════════════════════════════════════════════════════════════════════════
  //  AUDIT — routes auparavant en default-allow, désormais gardées.
  // ═══════════════════════════════════════════════════════════════════════════════════

  // ── Supprimer un programme / un cours (destructif) ──────────────────────────────────

  @Test
  void deleteProgram_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "DELETE", null)).isTrue();
  }

  @Test
  void deleteProgram_guardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "DELETE", null)).isTrue();
  }

  @Test
  void deleteProgram_programAdmin_denied() {
    // Admin DE programme (rôle programme) : peut MODIFIER (PATCH) mais PAS supprimer.
    loggedIn(user(5)); // aucun rôle global
    assertThat(service().isAllowed(EMAIL, "/api/programs/7", "DELETE", null)).isFalse();
  }

  @Test
  void deleteCourse_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/courses/1", "DELETE", null)).isTrue();
  }

  @Test
  void deleteCourse_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1", "DELETE", null)).isFalse();
  }

  // ── Modifier le profil d'un usager par id (PATCH /users/{userId}) ───────────────────

  @Test
  void updateUser_self_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/5", "PATCH", "{}")).isTrue();
  }

  @Test
  void updateUser_otherByNonAdmin_denied() {
    loggedIn(user(5)); // édite l'usager 9 sans être admin
    assertThat(service().isAllowed(EMAIL, "/api/users/9", "PATCH", "{}")).isFalse();
  }

  @Test
  void updateUser_otherByGuardian_allowed() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/users/9", "PATCH", "{}")).isTrue();
  }

  // ── Créer / gérer un forum (contenu de cours) ───────────────────────────────────────

  @Test
  void addForumToCourse_teacher_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/forums", "POST", "{\"courseId\":1}"))
        .isTrue();
  }

  @Test
  void addForumToCourse_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInCourse(5, 1, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/courses/forums", "POST", "{\"courseId\":1}"))
        .isFalse();
  }

  @Test
  void addForumToCourse_missingCourseId_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/courses/forums", "POST", "{}")).isFalse();
  }

  @Test
  void updateForum_teacher_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.TEACHER)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9", "PATCH", "{}")).isTrue();
  }

  @Test
  void deleteForum_globalAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/forums/9", "DELETE", null)).isTrue();
  }

  @Test
  void deleteForum_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.ADMIN)).thenReturn(false);
    when(membershipService.hasRoleInForumCourse(5, 9, RoleNames.TEACHER)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9", "DELETE", null)).isFalse();
  }

  // ── Lectures de forum ciblées (appartenance) ────────────────────────────────────────

  @Test
  void getForumById_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9", "GET", null)).isTrue();
  }

  @Test
  void getForumById_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9", "GET", null)).isFalse();
  }

  @Test
  void getSinglePost_notSubscribed_denied() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/forums/9/posts/40", "GET", null)).isFalse();
  }

  @Test
  void getForumOfCourse_subscribed_allowed() {
    loggedIn(user(5));
    when(membershipService.canAccessForum(5, 9)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/courses/1/forums/9", "GET", null)).isTrue();
  }

  // ── Candidats à un rôle (listes d'usagers) ──────────────────────────────────────────

  @Test
  void globalRoleCandidates_admin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(
            service()
                .isAllowed(EMAIL, "/api/roles/global/candidates", "GET", null, "roleId=2"))
        .isTrue();
  }

  @Test
  void globalRoleCandidates_student_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/roles/global/candidates", "GET", null)).isFalse();
  }

  @Test
  void programRoleCandidates_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/programs/7/role-candidates", "GET", null)).isTrue();
  }

  @Test
  void programRoleCandidates_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/programs/7/role-candidates", "GET", null))
        .isFalse();
  }

  // ── Abonnement à des programmes (POST /programs/users) : self only ──────────────────

  @Test
  void addUserToPrograms_self_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/programs/users", "POST", "{\"id\":5}")).isTrue();
  }

  @Test
  void addUserToPrograms_selfAsString_allowed() {
    // RÉGRESSION : le front envoie id depuis localStorage → chaîne "5" (pas 5). Le self-check
    // doit tolérer une chaîne numérique, sinon join programme = 403 pour tout le monde.
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/programs/users", "POST", "{\"id\":\"5\"}")).isTrue();
  }

  @Test
  void addUserToPrograms_other_denied() {
    loggedIn(user(5)); // tente d'abonner l'usager 9
    assertThat(service().isAllowed(EMAIL, "/api/programs/users", "POST", "{\"id\":9}")).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/programs/users", "POST", "{\"id\":\"9\"}")).isFalse();
  }

  // ── Lectures de données d'usager (hors /me) ─────────────────────────────────────────

  @Test
  void getUser_self_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/5", "GET", null)).isTrue();
  }

  @Test
  void getUser_otherByNonAdmin_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/9", "GET", null)).isFalse();
  }

  @Test
  void getUser_otherByAdmin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/users/9", "GET", null)).isTrue();
  }

  @Test
  void getUserEnrollments_self_allowed() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/5/enrollments", "GET", null)).isTrue();
  }

  @Test
  void getUserEnrollments_other_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/9/enrollments", "GET", null)).isFalse();
  }

  @Test
  void getUserByUsername_admin_allowed() {
    loggedIn(user(5, RoleNames.ADMIN));
    assertThat(service().isAllowed(EMAIL, "/api/users/username/rosie", "GET", null)).isTrue();
  }

  @Test
  void getUserByUsername_student_denied() {
    loggedIn(user(5));
    assertThat(service().isAllowed(EMAIL, "/api/users/username/rosie", "GET", null)).isFalse();
  }

  @Test
  void getUsersByRoleInProgram_programAdmin_allowed() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(true);
    assertThat(service().isAllowed(EMAIL, "/api/users/role/1/programs/7", "GET", null)).isTrue();
  }

  @Test
  void getUsersByRoleInProgram_student_denied() {
    loggedIn(user(5));
    when(membershipService.hasRoleInProgram(5, 7, RoleNames.ADMIN)).thenReturn(false);
    assertThat(service().isAllowed(EMAIL, "/api/users/role/1/programs/7", "GET", null)).isFalse();
  }

  // ── Chemin encodé : décodé comme le fait core avant la recherche de règle ──────────
  // Le gateway transmet le chemin brut ; core décode avant de router. Sans décodage ici,
  // /api/audit%2Dlogs échappait à la règle du journal d'audit (lecture par défaut autorisée).

  @Test
  void cheminEncode_etudiant_refuse() {
    lenient().when(userRepository.findByEmail(EMAIL)).thenReturn(Optional.of(user(5)));
    assertThat(service().isAllowed(EMAIL, "/api/audit%2Dlogs", "GET", null)).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/audit-l%6Fgs", "GET", null)).isFalse();
  }

  @Test
  void cheminEncode_gardien_garde_son_acces() {
    loggedIn(user(5, RoleNames.GUARDIAN));
    assertThat(service().isAllowed(EMAIL, "/api/audit%2Dlogs", "GET", null)).isTrue();
  }

  @Test
  void cheminDoublementEncode_refuse() {
    // %252D se décode en « %2D » : jamais légitime, refusé même pour une route sans règle.
    assertThat(service().isAllowed(EMAIL, "/api/audit%252Dlogs", "GET", null)).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/catalogue%2541", "GET", null)).isFalse();
  }

  @Test
  void cheminEncodageInvalide_refuse() {
    assertThat(service().isAllowed(EMAIL, "/api/audit%ZZlogs", "GET", null)).isFalse();
    assertThat(service().isAllowed(EMAIL, "/api/audit-logs%", "GET", null)).isFalse();
  }
}
