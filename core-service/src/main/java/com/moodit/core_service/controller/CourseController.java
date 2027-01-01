package com.moodit.core_service.controller;

// Model
import com.moodit.core_service.dto.CourseDTO;
import com.moodit.core_service.dto.CourseUpdateDTO;
import com.moodit.core_service.dto.ForumDTO;
import com.moodit.core_service.dto.QuizDTO;
import com.moodit.core_service.dto.QuizDetailDTO;
import com.moodit.core_service.dto.SectionChangeRequest;
import com.moodit.core_service.realtime.dto.ItemChangeDto;

// Service
import com.moodit.core_service.dto.UserCreateInCoursesDTO;
import com.moodit.core_service.service.CourseService;

import com.moodit.core_service.service.ForumService;
import com.moodit.core_service.service.QuizService;
import com.moodit.core_service.service.QuizHarnessGuard;
import lombok.RequiredArgsConstructor;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import java.util.List;

@RestController
@RequestMapping("/courses")
@RequiredArgsConstructor
public class CourseController {

  private final CourseService courseService;
  private final ForumService forumService;
  private final QuizService quizService;
  private final QuizHarnessGuard harnessGuard;

  @GetMapping("/{courseId}")
  public ResponseEntity<?> findCourse(@PathVariable Integer courseId) {
    return ResponseEntity.ok(courseService.findById(courseId));
  }

  @GetMapping("/{courseId}/forums")
  public ResponseEntity<List<ForumDTO>> getForumsByCourse(
      @PathVariable Integer courseId, @RequestParam(required = false) Integer typeId) {

    return ResponseEntity.ok(courseService.getForumsByCourseAndType(courseId, typeId));
  }

  @GetMapping("/{courseId}/forums/{forumId}")
  public ResponseEntity<ForumDTO> getForumByCourseAndId(
      @PathVariable Integer courseId, @PathVariable Integer forumId) {

    return ResponseEntity.ok(courseService.getForumByIdInCourse(courseId, forumId));
  }

  @PostMapping("/forums")
  public ResponseEntity<ForumDTO> addForumToCourse(@RequestBody ForumDTO request) {

    return ResponseEntity.ok(courseService.addForumToCourse(request));
  }

  @PostMapping("/users")
  public ResponseEntity<List<CourseDTO>> addUserToCourses(
      @RequestBody UserCreateInCoursesDTO request) {

    return ResponseEntity.ok(courseService.syncUserCourses(request));
  }

  @PatchMapping("/{courseId}")
  public ResponseEntity<CourseDTO> updateCourse(
      @PathVariable Integer courseId, @RequestBody CourseUpdateDTO request) {

    return ResponseEntity.ok(courseService.updateCourse(courseId, request));
  }

  /**
   * Modification d'une SECTION (canal 'text' / forum) : create/rename/delete/reorder d'un
   * Forum. Endpoint distinct de PATCH /{courseId} (qui édite titre/code/programmes). Renvoie
   * le changement appliqué (avec l'id RÉEL pour un create) ; diffuse `section:changed` en WS.
   */
  @PatchMapping("/{courseId}/sections")
  public ResponseEntity<ItemChangeDto> changeSection(
      @PathVariable Integer courseId, @RequestBody SectionChangeRequest request) {

    return ResponseEntity.ok(
        courseService.changeSection(courseId, request.getSectionType(), request.getChange()));
  }

  @DeleteMapping("/{courseId}")
  public ResponseEntity<Void> deleteCourse(@PathVariable Integer courseId) {
    courseService.deleteCourse(courseId);
    return ResponseEntity.noContent().build();
  }

  @DeleteMapping("/{courseId}/users/{userId}")
  public ResponseEntity<Void> removeUserFromCourse(
      @PathVariable Integer courseId, @PathVariable Integer userId) {
    courseService.removeUserFromCourse(courseId, userId);
    return ResponseEntity.noContent().build();
  }

  // ── Quiz d'un cours ──────────────────────────────────────────────────────────

  /**
   * Quiz PUBLIÉS d'un cours (méta seule) — vue ÉTUDIANT, ouverte à tout membre. N'expose JAMAIS
   * les brouillons : la vue ÉDITEUR passe par la route dédiée {@code /{courseId}/quizzes/manage}
   * (gatée par le permission-service).
   */
  @GetMapping("/{courseId}/quizzes")
  public ResponseEntity<List<QuizDTO>> getQuizzesByCourse(@PathVariable Integer courseId) {
    return ResponseEntity.ok(quizService.listQuizzes(courseId, true));
  }

  /**
   * Quiz d'un cours pour la GESTION DE CONTENU (vue éditeur) : TOUS, brouillons compris. Route
   * DÉDIÉE (distincte de la vue étudiant) pour que le permission-service puisse la gater par rôle
   * (Administrateur/Gardien global, ou Administrateur/Enseignant du programme du cours) — le path,
   * lui, est visible du permission-service (contrairement à un query param).
   */
  @GetMapping("/{courseId}/quizzes/manage")
  public ResponseEntity<List<QuizDTO>> getManagedQuizzesByCourse(@PathVariable Integer courseId) {
    return ResponseEntity.ok(quizService.listQuizzes(courseId, false));
  }

  /**
   * Crée un quiz complet (méta + questions) dans le cours. Autorisation par rôle assurée en amont
   * par le permission-service (règle POST /courses/{courseId}/quizzes).
   */
  @PostMapping("/{courseId}/quizzes")
  public ResponseEntity<QuizDetailDTO> createQuiz(
      @PathVariable Integer courseId,
      @RequestBody QuizDetailDTO request,
      @RequestHeader(value = "X-User-Email", required = false) String user) {
    harnessGuard.requirePublishable(null, request, user); // avant toute écriture (#116)
    return ResponseEntity.ok(quizService.createQuiz(courseId, request));
  }

  /**
   * Réordonne les quiz du cours (ids dans le nouvel ordre). Autorisation par rôle assurée en amont
   * par le permission-service (règle PATCH /courses/{courseId}/quizzes/reorder).
   */
  @PatchMapping("/{courseId}/quizzes/reorder")
  public ResponseEntity<Void> reorderQuizzes(
      @PathVariable Integer courseId,
      @RequestBody List<Integer> quizIds) {
    quizService.reorderQuizzes(courseId, quizIds);
    return ResponseEntity.noContent().build();
  }
}
