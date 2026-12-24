package demo.erp;

import demo.erp.ErpError.Code;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.Function;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.stereotype.Component;

/**
 * Sessions and order locks, held in memory.
 *
 * <p>A lock belongs to a session and lasts until that session unlocks the order or ends. A session
 * runs one request at a time, so ending it (by logoff or expiry) never overtakes a running request,
 * and nothing runs in a session after it has ended. A client that lost a reply relies on this: once
 * it can lock the order again, the old request can no longer change it.
 */
@Component
@EnableConfigurationProperties(SessionRegistry.ErpUsers.class)
class SessionRegistry {

    static final Duration IDLE_TIMEOUT = Duration.ofMinutes(5);

    /** User names and passwords, from {@code erp.users.*}. */
    @ConfigurationProperties("erp")
    record ErpUsers(Map<String, String> users) {
        ErpUsers {
            users.forEach((user, password) -> {
                if (password.isBlank()) {
                    throw new IllegalStateException("No password set for ERP user " + user);
                }
            });
        }
    }

    final class Session {
        private final String id = UUID.randomUUID().toString();
        private final String user;
        private final ReentrantLock mutex = new ReentrantLock();
        // Both are only read and written while holding the mutex.
        private Instant lastUsed = clock.instant();
        private boolean ended;

        private Session(String user) {
            this.user = user;
        }

        String user() {
            return user;
        }

        void lock(String order) {
            String holder = orderLocks.get(order);
            if (holder != null && !holder.equals(id)) {
                endIfIdle(sessions.get(holder));
            }
            holder = orderLocks.putIfAbsent(order, id);
            if (holder != null && !holder.equals(id)) {
                throw new ErpError(Code.LOCKED_BY_OTHER);
            }
        }

        void unlock(String order) {
            if (!orderLocks.remove(order, id)) {
                throw new ErpError(Code.LOCK_NOT_HELD);
            }
        }

        void requireLock(String order) {
            if (!id.equals(orderLocks.get(order))) {
                throw new ErpError(Code.LOCK_NOT_HELD);
            }
        }

        private boolean idleTooLong() {
            return Duration.between(lastUsed, clock.instant()).compareTo(IDLE_TIMEOUT) > 0;
        }

        private void end() {
            ended = true;
            orderLocks.values().removeIf(id::equals);
            sessions.remove(id);
        }
    }

    private final Map<String, Session> sessions = new ConcurrentHashMap<>();
    /** Order number to the ID of the session that locked it. */
    private final Map<String, String> orderLocks = new ConcurrentHashMap<>();
    private final Map<String, String> passwords;
    private final Clock clock;

    SessionRegistry(ErpUsers users, Clock clock) {
        this.passwords = users.users();
        this.clock = clock;
    }

    /** Starts a session and returns its ID. */
    String logon(String user, String password) {
        String expected = passwords.get(user);
        if (expected == null || !MessageDigest.isEqual(
                expected.getBytes(StandardCharsets.UTF_8), password.getBytes(StandardCharsets.UTF_8))) {
            throw new ErpError(Code.BAD_LOGIN);
        }
        sessions.values().forEach(this::endIfIdle);
        Session session = new Session(user);
        sessions.put(session.id, session);
        return session.id;
    }

    /** Runs one request in a session, after any request of that session that is already running. */
    <T> T run(String sessionId, Function<Session, T> request) {
        Session session = sessions.get(sessionId);
        if (session == null) {
            throw new ErpError(Code.SESSION_INVALID);
        }
        session.mutex.lock();
        try {
            if (!session.ended && session.idleTooLong()) {
                session.end();
            }
            if (session.ended) {
                throw new ErpError(Code.SESSION_INVALID);
            }
            try {
                return request.apply(session);
            } finally {
                session.lastUsed = clock.instant();
            }
        } finally {
            session.mutex.unlock();
        }
    }

    /** Ends a session and releases its locks, waiting first for its running request. */
    void logoff(String sessionId) {
        run(sessionId, session -> {
            session.end();
            return null;
        });
    }

    private void endIfIdle(Session session) {
        // A session that is busy with a request is not idle. tryLock also rules out deadlock,
        // because the caller may be holding the mutex of its own session.
        if (session != null && session.mutex.tryLock()) {
            try {
                if (!session.ended && session.idleTooLong()) {
                    session.end();
                }
            } finally {
                session.mutex.unlock();
            }
        }
    }
}
