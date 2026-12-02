package ai.generativearchitects.slay400.http;

import java.util.Optional;

/**
 * The situations of section 5 of the gateway design, with the status, the {@code type} and the {@code title} that every front
 * end uses for them, so that they are worded the same way everywhere.
 *
 * <p>A status may have more than one kind. Exactly one kind of each status is its <em>default</em>: the one {@link #forStatus}
 * returns, and the one that {@link ProblemDetails#of(int, String, String)} uses for a bare status. A kind is the default
 * unless its constant says otherwise with the four-argument constructor ({@code false} as the last argument). A kind that is
 * not the default is only produced by a runtime that knows the situation, through {@link ProblemDetails#of(ProblemKind, String)}.
 */
public enum ProblemKind {

    /** The request fails validation. */
    REQUEST_INVALID(400, "request-invalid", "The request is not valid"),
    /** Authentication is missing or invalid (an Enterprise extension point). */
    UNAUTHORIZED(401, "authentication-required", "Authentication is required"),
    /** The caller is not authorised (an Enterprise extension point). */
    FORBIDDEN(403, "forbidden", "Forbidden"),
    /** An unknown tenant, environment or route. */
    NOT_FOUND(404, "not-found", "Not found"),
    /** The route exists, but not for this method. */
    METHOD_NOT_ALLOWED(405, "method-not-allowed", "Method not allowed"),
    /** The request body is larger than a front end allows. A front end answers this before the request reaches the
     *  pipeline here, so no body is read; the detail never repeats how large it was or the limit. */
    BODY_TOO_LARGE(413, "body-too-large", "The request body is too large"),
    /** The request line (method and address) is longer than a front end allows. Answered before the request reaches
     *  the pipeline here; the detail never repeats the address or the limit. */
    URI_TOO_LONG(414, "uri-too-long", "The request address is too long"),
    /** The program reported an error through the declared convention; the status is the one the error mapping gives. */
    PROGRAM_ERROR(422, "program-error", "The program reported an error"),
    /** The request's header fields are larger than a front end allows. Answered before the request reaches the
     *  pipeline here; the detail never repeats a header's name, value or the limit. */
    HEADERS_TOO_LARGE(431, "headers-too-large", "The request header fields are too large"),
    /** Something failed inside the gateway. */
    INTERNAL_ERROR(500, "internal-error", "Internal server error"),
    /** The program call failed, or IBM i returned an escape message. */
    PROGRAM_CALL_FAILED(502, "program-call-failed", "The program call failed"),
    /** The program returned more values than the bundle's response limit allows (codec problem VAL104). Not the default of
     *  502: a runtime picks it when the codec reports VAL104. The detail never holds a value of the response; naming the
     *  limit is the runtime's choice. */
    RESPONSE_TOO_LARGE(502, "response-too-large", "The program returned more data than the API allows", false),
    /** The connection pool is exhausted or IBM i is not reachable. */
    UNAVAILABLE(503, "service-unavailable", "Service unavailable"),
    /** The program call timed out. */
    TIMEOUT(504, "program-timeout", "The program did not answer in time");

    private final int status;
    private final String slug;
    private final String title;
    private final boolean statusDefault;

    ProblemKind(int status, String slug, String title) {
        this(status, slug, title, true);
    }

    ProblemKind(int status, String slug, String title, boolean statusDefault) {
        this.status = status;
        this.slug = slug;
        this.title = title;
        this.statusDefault = statusDefault;
    }

    /** Whether this is the kind that {@link #forStatus} returns for its status. Exactly one kind of each status is. */
    public boolean isStatusDefault() {
        return statusDefault;
    }

    /** The HTTP status. */
    public int status() {
        return status;
    }

    /** The {@code type} URI of RFC 9457: the base of {@link ProblemDetails#TYPE_BASE} and a fixed name. */
    public String type() {
        return ProblemDetails.TYPE_BASE + slug;
    }

    /** The {@code title}: a short summary of the kind of problem, the same for every occurrence. */
    public String title() {
        return title;
    }

    /** The default kind of this status, if the table has one. */
    public static Optional<ProblemKind> forStatus(int status) {
        for (ProblemKind kind : values()) {
            if (kind.status == status && kind.statusDefault) {
                return Optional.of(kind);
            }
        }
        return Optional.empty();
    }
}
