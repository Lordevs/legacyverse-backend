from rest_framework import status, permissions, serializers as rf_serializers
from rest_framework.decorators import api_view, permission_classes, action
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet
from django.shortcuts import get_object_or_404
from django.db.models import Q, Count, Case, When, IntegerField, Value
from django.http import Http404
from django.conf import settings
from openai import OpenAI
import logging
from drf_spectacular.utils import extend_schema, extend_schema_view, OpenApiParameter

from .models import Blog, Comment, Like, SavedBlog, BlogView
from .serializers import (
    BlogSerializer,
    BlogCreateSerializer,
    BlogUpdateSerializer,
    BlogListSerializer,
    BlogStatsSerializer,
    CommentSerializer,
    CommentCreateSerializer,
    SavedBlogSerializer,
    AIBlogGenerationSerializer,
    AITitleGenerationSerializer,
    AIContentGenerationSerializer,
    AIContentRewriteSerializer,
)

logger = logging.getLogger(__name__)

client = OpenAI(api_key=settings.OPENAI_API_KEY)


# ── Inline response serializers ───────────────────────────────────────────────
class _LikeResponseSerializer(rf_serializers.Serializer):
    is_liked = rf_serializers.BooleanField()
    likes_count = rf_serializers.IntegerField()

class _SaveResponseSerializer(rf_serializers.Serializer):
    is_saved = rf_serializers.BooleanField()

class _ViewedResponseSerializer(rf_serializers.Serializer):
    viewed = rf_serializers.BooleanField()

class _SearchResponseSerializer(rf_serializers.Serializer):
    count = rf_serializers.IntegerField()
    results = BlogListSerializer(many=True)

class _AIBlogResponseSerializer(rf_serializers.Serializer):
    title = rf_serializers.CharField()
    content = rf_serializers.CharField()
    content_source = rf_serializers.CharField()
    ai_prompt = rf_serializers.CharField()

class _AITitleResponseSerializer(rf_serializers.Serializer):
    title = rf_serializers.CharField()
    tone = rf_serializers.CharField()
    original_prompt = rf_serializers.CharField()

class _AIContentResponseSerializer(rf_serializers.Serializer):
    content = rf_serializers.CharField()
    title = rf_serializers.CharField()
    tone = rf_serializers.CharField()
    length = rf_serializers.CharField()
    original_prompt = rf_serializers.CharField()

class _AIRewriteResponseSerializer(rf_serializers.Serializer):
    rewritten_content = rf_serializers.CharField()
    original_content = rf_serializers.CharField()
    tone = rf_serializers.CharField()
    style = rf_serializers.CharField()
    instruction = rf_serializers.CharField(allow_blank=True)

class _BlogErrorSerializer(rf_serializers.Serializer):
    error = rf_serializers.CharField()
# ─────────────────────────────────────────────────────────────────────────────


@extend_schema_view(
    list=extend_schema(
        tags=["Blogs"],
        summary="List all public blogs (+ own drafts if authenticated)",
        responses={200: BlogListSerializer(many=True)},
        parameters=[
            OpenApiParameter("author", str, description="Filter by author UUID"),
            OpenApiParameter("status", str, enum=["public", "draft"], description="Filter by status"),
            OpenApiParameter("tags", str, description="Comma-separated tag filter"),
            OpenApiParameter("search", str, description="Full-text search across title, content, tags, author"),
        ],
    ),
    create=extend_schema(
        tags=["Blogs"],
        summary="Create a new blog post",
        request=BlogCreateSerializer,
        responses={201: BlogListSerializer},
    ),
    retrieve=extend_schema(
        tags=["Blogs"],
        summary="Get a single blog post by UUID",
        responses={200: BlogSerializer},
    ),
    update=extend_schema(
        tags=["Blogs"],
        summary="Replace a blog post (full update)",
        request=BlogUpdateSerializer,
        responses={200: BlogSerializer},
    ),
    partial_update=extend_schema(
        tags=["Blogs"],
        summary="Partially update a blog post",
        request=BlogUpdateSerializer,
        responses={200: BlogSerializer},
    ),
    destroy=extend_schema(
        tags=["Blogs"],
        summary="Delete a blog post",
        responses={204: None},
    ),
    like=extend_schema(
        tags=["Blogs"],
        summary="Toggle like on a blog post",
        responses={200: _LikeResponseSerializer},
    ),
    save=extend_schema(
        tags=["Blogs"],
        summary="Bookmark or unbookmark a blog post",
        responses={200: _SaveResponseSerializer},
    ),
    track_view=extend_schema(
        tags=["Blogs"],
        summary="Record a view for analytics",
        responses={200: _ViewedResponseSerializer},
    ),
    search=extend_schema(
        tags=["Blogs"],
        summary="Ranked full-text search across public blog titles and content",
        responses={200: _SearchResponseSerializer},
        parameters=[
            OpenApiParameter("q", str, required=True, description="Search string"),
            OpenApiParameter("limit", int, description="Max results (default 20)"),
        ],
    ),
)
class BlogViewSet(ModelViewSet):
    """
    ViewSet for blog CRUD operations
    """

    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_serializer_class(self):
        if self.action == "create":
            return BlogCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return BlogUpdateSerializer
        elif self.action == "list":
            return BlogListSerializer
        return BlogSerializer

    def get_queryset(self):
        queryset = (
            Blog.objects.select_related("author")
            .prefetch_related("likes", "comments", "saved_by_users")
            .annotate(
                likes_count=Count(
                    "likes", filter=Q(likes__is_liked=True), distinct=True
                ),
                comments_count=Count("comments", distinct=True),
                views_count=Count("views", distinct=True),
            )
        )

        # Filter by status for public access
        if not self.request.user.is_authenticated:
            queryset = queryset.filter(status="public")
        elif self.action == "list":
            # For authenticated users, show their own drafts and all public blogs
            queryset = queryset.filter(Q(status="public") | Q(author=self.request.user))

        # Filter by author if specified
        author_id = self.request.query_params.get("author")
        if author_id:
            queryset = queryset.filter(author_id=author_id)

        # Filter by status
        status_filter = self.request.query_params.get("status")
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        # Filter by tags
        tags = self.request.query_params.get("tags")
        if tags:
            tag_list = [tag.strip() for tag in tags.split(",")]
            for tag in tag_list:
                queryset = queryset.filter(tags__icontains=tag)

        # Search functionality
        search = self.request.query_params.get("search")
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search)
                | Q(content__icontains=search)
                | Q(excerpt__icontains=search)
                | Q(tags__icontains=search)
                | Q(author__fullname__icontains=search)
                | Q(author__username__icontains=search)
            )

        return queryset.order_by("-created_at")

    def perform_create(self, serializer):
        serializer.save(author=self.request.user)

    def create(self, request, *args, **kwargs):
        """Override create to return full blog data like list API"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)

        # Get the created blog instance with all annotations
        blog = (
            Blog.objects.select_related("author")
            .prefetch_related("likes", "comments", "saved_by_users")
            .annotate(
                likes_count=Count(
                    "likes", filter=Q(likes__is_liked=True), distinct=True
                ),
                comments_count=Count("comments", distinct=True),
                views_count=Count("views", distinct=True),
            )
            .get(id=serializer.instance.id)
        )

        # Use BlogListSerializer to return the same format as list API
        response_serializer = BlogListSerializer(blog, context={"request": request})
        headers = self.get_success_headers(response_serializer.data)
        return Response(
            response_serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )

    def perform_update(self, serializer):
        # Only allow authors to update their own blogs
        if serializer.instance.author != self.request.user:
            raise PermissionError("You can only update your own blogs")
        serializer.save()

    def perform_destroy(self, instance):
        # Only allow authors to delete their own blogs
        if instance.author != self.request.user:
            raise PermissionError("You can only delete your own blogs")
        instance.delete()

    @action(detail=False, methods=["get"], permission_classes=[permissions.AllowAny])
    def search(self, request):
        """Partial search across title and content with simple relevance ranking.
        Ranking priority: exact title > partial title > partial content.
        Optional query params:
        - q: search string (required)
        - limit: max results (default 20)
        """
        query = request.query_params.get("q", "").strip()
        if not query:
            return Response(
                {"detail": "Missing q parameter"}, status=status.HTTP_400_BAD_REQUEST
            )

        limit = request.query_params.get("limit")
        try:
            limit = int(limit) if limit else 20
        except ValueError:
            limit = 20

        # Elasticsearch ranks when it is configured (typos, tags, author names); otherwise the database does.
        # Only public posts are searchable; authors reach their drafts through list().
        from . import search as post_search

        results, _engine = post_search.search_posts(query, limit)
        count = len(results)

        # Use list serializer for compact results
        serializer = BlogListSerializer(
            results, many=True, context={"request": request}
        )
        return Response({"count": count, "results": serializer.data})

    @action(
        detail=True, methods=["post"], permission_classes=[permissions.IsAuthenticated]
    )
    def like(self, request, pk=None):
        """Toggle like for a blog"""
        blog = self.get_object()
        like, created = Like.objects.get_or_create(
            blog=blog, user=request.user, defaults={"is_liked": True}
        )

        if not created:
            like.is_liked = not like.is_liked
            like.save()

        return Response(
            {
                "is_liked": like.is_liked,
                "likes_count": blog.likes.filter(is_liked=True).count(),
            }
        )

    @action(
        detail=True, methods=["post"], permission_classes=[permissions.IsAuthenticated]
    )
    def save(self, request, pk=None):
        """Save or unsave a blog"""
        blog = self.get_object()
        saved_blog, created = SavedBlog.objects.get_or_create(
            blog=blog, user=request.user
        )

        if not created:
            saved_blog.delete()
            is_saved = False
        else:
            is_saved = True

        return Response({"is_saved": is_saved})

    @action(
        detail=True, methods=["get"], permission_classes=[permissions.IsAuthenticated]
    )
    def track_view(self, request, pk=None):
        """Track blog view for analytics"""
        blog = self.get_object()

        # Get client IP
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for:
            ip_address = x_forwarded_for.split(",")[0]
        else:
            ip_address = request.META.get("REMOTE_ADDR")

        # Create view record (only if not already viewed recently)
        view, created = BlogView.objects.get_or_create(
            blog=blog,
            user=request.user,
            defaults={"ip_address": ip_address},
        )

        return Response({"viewed": created})


@extend_schema_view(
    list=extend_schema(
        tags=["Comments"],
        summary="List top-level comments for a blog post",
        responses={200: CommentSerializer(many=True)},
    ),
    create=extend_schema(
        tags=["Comments"],
        summary="Add a comment (or reply) to a blog post",
        request=CommentCreateSerializer,
        responses={201: CommentSerializer},
    ),
    retrieve=extend_schema(
        tags=["Comments"],
        summary="Get a single comment by ID",
        responses={200: CommentSerializer},
    ),
    update=extend_schema(
        tags=["Comments"],
        summary="Replace a comment (full update)",
        request=CommentCreateSerializer,
        responses={200: CommentSerializer},
    ),
    partial_update=extend_schema(
        tags=["Comments"],
        summary="Partially update a comment",
        request=CommentCreateSerializer,
        responses={200: CommentSerializer},
    ),
    destroy=extend_schema(
        tags=["Comments"],
        summary="Delete a comment",
        responses={204: None},
    ),
)
class CommentViewSet(ModelViewSet):
    """
    ViewSet for comment CRUD operations
    """

    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_serializer_class(self):
        if self.action == "create":
            return CommentCreateSerializer
        return CommentSerializer

    def get_queryset(self):
        blog_id = self.kwargs.get("blog_pk")
        if blog_id:
            # If 'pk' is present, retrieve the specific comment (parent or child)
            comment_pk = self.kwargs.get("pk")
            if comment_pk:
                return (
                    Comment.objects.filter(blog_id=blog_id, pk=comment_pk)
                    .select_related("author")
                    .prefetch_related("replies__author")
                )
            # Otherwise, list all comments for the blog (top-level only for list action)
            if self.action == "list":
                return (
                    Comment.objects.filter(blog_id=blog_id, parent_comment__isnull=True)
                    .select_related("author")
                    .prefetch_related("replies__author")
                    .order_by("-created_at")
                )
            # For retrieve/update/destroy, allow any comment (parent or child)
            return (
                Comment.objects.filter(blog_id=blog_id)
                .select_related("author")
                .prefetch_related("replies__author")
            )
        return Comment.objects.none()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["blog_id"] = self.kwargs.get("blog_pk")
        return context

    def perform_create(self, serializer):
        blog_id = self.kwargs.get("blog_pk")
        blog = get_object_or_404(Blog, id=blog_id)
        serializer.save(blog=blog, author=self.request.user)

    def perform_update(self, serializer):
        # Only allow authors to update their own comments
        if serializer.instance.author != self.request.user:
            raise PermissionError("You can only update your own comments")
        serializer.save(is_edited=True)

    def perform_destroy(self, instance):
        # Only allow authors to delete their own comments
        if instance.author != self.request.user:
            raise PermissionError("You can only delete your own comments")
        instance.delete()


@extend_schema(
    tags=["AI"],
    request=AIBlogGenerationSerializer,
    responses={200: _AIBlogResponseSerializer, 400: _BlogErrorSerializer, 500: _BlogErrorSerializer},
    summary="Generate a full blog post using OpenAI GPT",
)
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def generate_ai_blog(request):
    """
    Generate or rewrite blog content using OpenAI
    """
    serializer = AIBlogGenerationSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Initialize OpenAI client
        client = OpenAI(api_key=settings.OPENAI_API_KEY)
        if not client:
            return Response(
                {"error": "OpenAI API key not configured"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        prompt = serializer.validated_data["prompt"]
        content_source = serializer.validated_data["content_source"]
        title = serializer.validated_data.get("title", "")

        # Create different prompts based on content source
        if content_source == "ai_generated":
            system_prompt = """You are a professional blog writer. Create an engaging, well-structured blog post based on the user's prompt. 
            The blog should be informative, well-organized with clear headings, and written in a professional yet accessible tone."""
            user_prompt = f"Write a blog post about: {prompt}"
        else:  # ai_rewritten
            system_prompt = """You are a professional blog editor. Rewrite the provided content to make it more engaging, clear, and well-structured. 
            Improve the flow, clarity, and overall quality while maintaining the original meaning and key points."""
            user_prompt = f"Rewrite this content to make it better: {prompt}"

        # Generate content using OpenAI
        response = client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=2000,
            temperature=0.7,
        )

        generated_content = (
            response.choices[0].message.content.strip()
            if response.choices[0].message.content
            else ""
        )

        # Extract title if not provided
        if not title and content_source == "ai_generated":
            # Try to extract title from generated content
            lines = generated_content.split("\n") if generated_content else []
            for line in lines:
                if (
                    line.strip()
                    and not line.startswith("#")
                    and len(line.strip()) < 100
                ):
                    title = line.strip()
                    break

        return Response(
            {
                "title": title,
                "content": generated_content,
                "content_source": content_source,
                "ai_prompt": prompt,
            }
        )

    except Exception as e:
        logger.error(f"OpenAI API error: {str(e)}")
        return Response(
            {"error": "Failed to generate content. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@extend_schema(
    tags=["AI"],
    request=AITitleGenerationSerializer,
    responses={200: _AITitleResponseSerializer, 400: _BlogErrorSerializer, 500: _BlogErrorSerializer},
    summary="Generate a blog title using OpenAI GPT",
)
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def generate_ai_title(request):
    """
    Generate blog title using OpenAI
    """
    serializer = AITitleGenerationSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Initialize OpenAI client
        client = OpenAI(api_key=settings.OPENAI_API_KEY)
        if not client:
            return Response(
                {"error": "OpenAI API key not configured"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        prompt = serializer.validated_data["prompt"]
        content = serializer.validated_data.get("content", "")
        tone = serializer.validated_data.get("tone", "professional")

        # Create system prompt based on tone
        tone_instructions = {
            "professional": "professional and authoritative",
            "casual": "casual and friendly",
            "creative": "creative and engaging",
            "informative": "informative and educational",
            "engaging": "engaging and compelling",
        }

        system_prompt = f"""You are a professional blog title generator. Create a {tone_instructions.get(tone, "professional")} blog title based on the user's prompt. 
        The title should be:
        - Catchy and attention-grabbing
        - SEO-friendly
        - Between 40-60 characters
        - Clear and descriptive
        - Appropriate for the {tone} tone
        
        Return only the title, no additional text."""

        user_prompt = f"Generate a blog title for: {prompt}"
        if content:
            user_prompt += f"\n\nContent context: {content[:500]}..."

        # Generate title using OpenAI
        response = client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=100,
            temperature=0.8,
        )

        generated_title = (
            response.choices[0].message.content.strip()
            if response.choices[0].message.content
            else ""
        )

        return Response(
            {"title": generated_title, "tone": tone, "original_prompt": prompt}
        )

    except Exception as e:
        logger.error(f"OpenAI API error for title generation: {str(e)}")
        return Response(
            {"error": "Failed to generate title. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@extend_schema(
    tags=["AI"],
    request=AIContentGenerationSerializer,
    responses={200: _AIContentResponseSerializer, 400: _BlogErrorSerializer, 500: _BlogErrorSerializer},
    summary="Generate blog body content using OpenAI GPT",
)
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def generate_ai_content(request):
    """
    Generate blog content using OpenAI
    """
    serializer = AIContentGenerationSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Initialize OpenAI client
        client = OpenAI(api_key=settings.OPENAI_API_KEY)
        if not client:
            return Response(
                {"error": "OpenAI API key not configured"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        prompt = serializer.validated_data["prompt"]
        title = serializer.validated_data.get("title", "")
        tone = serializer.validated_data.get("tone", "professional")
        length = serializer.validated_data.get("length", "medium")

        # Create system prompt based on tone and length
        tone_instructions = {
            "professional": "professional and authoritative",
            "casual": "casual and friendly",
            "creative": "creative and engaging",
            "informative": "informative and educational",
            "engaging": "engaging and compelling",
        }

        length_instructions = {
            "short": "300-500 words",
            "medium": "500-1000 words",
            "long": "1000+ words",
        }

        system_prompt = f"""You are a professional blog writer. Create an engaging, well-structured blog post based on the user's prompt. 
        The blog should be:
        - {tone_instructions.get(tone, "professional")} in tone
        - Approximately {length_instructions.get(length, "500-1000 words")} in length
        - Well-organized with clear headings and subheadings
        - Informative and valuable to readers
        - Written in a {tone} style
        
        Structure the content with proper headings (use ## for main headings, ### for subheadings) and make it engaging and easy to read."""

        user_prompt = f"Write a blog post about: {prompt}"
        if title:
            user_prompt += f"\n\nTitle: {title}"

        # Adjust max_tokens based on length
        max_tokens_map = {"short": 1000, "medium": 2000, "long": 3000}

        # Generate content using OpenAI
        response = client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens_map.get(length, 2000),
            temperature=0.7,
        )

        generated_content = (
            response.choices[0].message.content.strip()
            if response.choices[0].message.content
            else ""
        )

        return Response(
            {
                "content": generated_content,
                "title": title,
                "tone": tone,
                "length": length,
                "original_prompt": prompt,
            }
        )

    except Exception as e:
        logger.error(f"OpenAI API error for content generation: {str(e)}")
        return Response(
            {"error": "Failed to generate content. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@extend_schema(
    tags=["AI"],
    request=AIContentRewriteSerializer,
    responses={200: _AIRewriteResponseSerializer, 400: _BlogErrorSerializer, 500: _BlogErrorSerializer},
    summary="Rewrite existing blog content using OpenAI GPT",
)
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def rewrite_ai_content(request):
    """
    Rewrite existing content using OpenAI
    """
    serializer = AIContentRewriteSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        # Initialize OpenAI client
        client = OpenAI(api_key=settings.OPENAI_API_KEY)
        if not client:
            return Response(
                {"error": "OpenAI API key not configured"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        content = serializer.validated_data["content"]
        instruction = serializer.validated_data.get("instruction", "")
        tone = serializer.validated_data.get("tone", "professional")
        style = serializer.validated_data.get("style", "improve_clarity")

        # Create system prompt based on style and tone
        tone_instructions = {
            "professional": "professional and authoritative",
            "casual": "casual and friendly",
            "creative": "creative and engaging",
            "informative": "informative and educational",
            "engaging": "engaging and compelling",
        }

        style_instructions = {
            "improve_clarity": "improve clarity and readability while maintaining the original meaning",
            "make_engaging": "make it more engaging and compelling to read",
            "simplify": "simplify the language and make it more accessible",
            "professional": "make it more professional and formal",
            "casual": "make it more casual and conversational",
        }

        system_prompt = f"""You are a professional content editor. Rewrite the provided content to {style_instructions.get(style, "improve clarity")}. 
        The rewritten content should be:
        - {tone_instructions.get(tone, "professional")} in tone
        - Well-structured and easy to read
        - Maintain the original meaning and key points
        - Improved in terms of {style}
        - Engaging and valuable to readers
        
        Preserve the original structure and formatting where appropriate, but improve the overall quality."""

        user_prompt = f"Rewrite this content:\n\n{content}"
        if instruction:
            user_prompt += f"\n\nAdditional instruction: {instruction}"

        # Generate rewritten content using OpenAI
        response = client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=3000,
            temperature=0.6,
        )

        rewritten_content = (
            response.choices[0].message.content.strip()
            if response.choices[0].message.content
            else ""
        )

        return Response(
            {
                "rewritten_content": rewritten_content,
                "original_content": content,
                "tone": tone,
                "style": style,
                "instruction": instruction,
            }
        )

    except Exception as e:
        logger.error(f"OpenAI API error for content rewriting: {str(e)}")
        return Response(
            {"error": "Failed to rewrite content. Please try again."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@extend_schema(
    tags=["Blogs"],
    responses={200: SavedBlogSerializer(many=True)},
    summary="List all blogs bookmarked by the authenticated user",
)
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def user_saved_blogs(request):
    """
    Get all blogs saved by the authenticated user
    """
    saved_blogs = (
        SavedBlog.objects.filter(user=request.user)
        .select_related("blog__author")
        .order_by("-created_at")
    )

    serializer = SavedBlogSerializer(
        saved_blogs, many=True, context={"request": request}
    )
    return Response(serializer.data)


@extend_schema(
    tags=["Blogs"],
    responses={200: BlogSerializer(many=True)},
    summary="List all blogs authored by the authenticated user",
)
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def user_blogs(request):
    """
    Get all blogs by the authenticated user
    """
    blogs = (
        Blog.objects.filter(author=request.user)
        .annotate(
            likes_count=Count("likes", filter=Q(likes__is_liked=True)),
            comments_count=Count("comments"),
        )
        .order_by("-created_at")
    )
    serializer = BlogSerializer(blogs, many=True, context={"request": request})
    return Response(serializer.data)


# Blog stats endpoint


@extend_schema(
    tags=["Blogs"],
    responses={200: BlogStatsSerializer},
    summary="Get blog statistics for the authenticated user (counts, views)",
)
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def user_blog_stats(request):
    """
    Get blog stats for the authenticated user
    """
    blogs = Blog.objects.filter(author=request.user)
    total_blogs = blogs.count()
    # Status-wise count
    status_counts = blogs.values("status").annotate(count=Count("id"))
    status_dict = {item["status"]: item["count"] for item in status_counts}
    # Views per blog
    views_per_blog = {}
    for blog in blogs:
        views_per_blog[str(blog.id)] = blog.views.count()
    # Total views
    total_views = sum(views_per_blog.values())
    data = {
        "total_blogs": total_blogs,
        "status_counts": status_dict,
        "views_per_blog": views_per_blog,
        "total_views": total_views,
    }
    serializer = BlogStatsSerializer(data)
    return Response(serializer.data)


@extend_schema(
    tags=["Blogs"],
    responses={200: BlogSerializer, 404: None},
    summary="Get blog detail by SEO-friendly slug (public)",
)
@api_view(["GET"])
@permission_classes([permissions.AllowAny])
def blog_detail_by_slug(request, slug):
    """
    Get blog detail by slug (for SEO-friendly URLs)
    """
    try:
        blog = (
            Blog.objects.select_related("author")
            .prefetch_related("likes", "comments__author", "saved_by_users")
            .annotate(
                likes_count=Count("likes", filter=Q(likes__is_liked=True)),
                comments_count=Count("comments"),
            )
            .get(slug=slug)
        )
    except Blog.DoesNotExist:
        raise Http404("Blog not found")

    # Check if user can view this blog
    if blog.status != "public" and (
        not request.user.is_authenticated or blog.author != request.user
    ):
        raise Http404("Blog not found")

    # Track view
    if request.user.is_authenticated:
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for:
            ip_address = x_forwarded_for.split(",")[0]
        else:
            ip_address = request.META.get("REMOTE_ADDR")
        BlogView.objects.get_or_create(
            blog=blog, user=request.user, defaults={"ip_address": ip_address}
        )

    from .serializers import BlogDetailSerializer

    # Use BlogDetailSerializer to exclude comments and include views_count
    blog.views_count = blog.views.count()
    serializer = BlogDetailSerializer(blog, context={"request": request})
    return Response(serializer.data)


@extend_schema(
    tags=["Community"],
    summary="Search posts and people",
    parameters=[OpenApiParameter("q", str, required=True), OpenApiParameter("limit", int)],
)
@api_view(["GET"])
@permission_classes([permissions.AllowAny])
def community_search(request):
    """Posts and members matching ``q`` (Elasticsearch when configured, the database otherwise)."""
    from . import search

    query = request.query_params.get("q", "").strip()
    try:
        limit = max(1, min(int(request.query_params.get("limit", 8)), 20))
    except ValueError:
        limit = 8
    if len(query) < 2:
        return Response({"engine": "database", "users": [], "posts": []})

    posts, post_engine = search.search_posts(query, limit)
    users, user_engine = search.search_users(query, min(limit, 6))
    people = []
    for user in users:
        image = getattr(getattr(user, "profile", None), "image", None)
        people.append(
            {
                "id": str(user.id),
                "name": user.fullname,
                "username": user.username,
                "photo": request.build_absolute_uri(image.url) if image else None,
            }
        )
    return Response(
        {
            "engine": "elasticsearch" if "elasticsearch" in (post_engine, user_engine) else "database",
            "users": people,
            "posts": BlogListSerializer(posts, many=True, context={"request": request}).data,
        }
    )
