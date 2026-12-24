package demo.erp;

import static java.time.format.DateTimeFormatter.BASIC_ISO_DATE;
import static org.assertj.core.api.Assertions.assertThat;

import java.io.StringReader;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.sql.Connection;
import java.sql.DriverManager;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.locks.ReentrantLock;
import javax.sql.DataSource;
import javax.xml.parsers.DocumentBuilderFactory;
import javax.xml.transform.TransformerException;
import javax.xml.transform.TransformerFactory;
import javax.xml.transform.dom.DOMResult;
import javax.xml.xpath.XPathConstants;
import javax.xml.xpath.XPathFactory;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.context.ApplicationContext;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Primary;
import org.springframework.core.io.ClassPathResource;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.ws.test.server.MockWebServiceClient;
import org.springframework.ws.test.server.RequestCreators;
import org.springframework.ws.test.server.ResponseMatchers;
import org.springframework.xml.transform.StringSource;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.oracle.OracleContainer;
import org.testcontainers.utility.MountableFile;
import org.w3c.dom.Document;
import org.w3c.dom.NodeList;
import org.xml.sax.InputSource;

@Testcontainers
@SpringBootTest(
        webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT,
        properties = {
            "erp.users.BRIDGE=bridge-test-password",
            "erp.users.MUELLER=mueller-test-password",
            "spring.main.banner-mode=off"
        })
class PoEndpointTest {

    private static final String NS = "urn:demo-erp:po:v1";

    /** Open order, 4 lines; line 10 has quantity 100 and nothing received. */
    private static final String OPEN = "4500004711";
    /** Partly received order; line 10 has quantity 500, of which 200 received. */
    private static final String PARTLY = "4500004720";
    private static final String CLOSED = "4500004726";

    @Container
    @ServiceConnection
    static final OracleContainer ORACLE = new OracleContainer(
            // 23.26.4-slim, as in compose.yaml. Testcontainers takes a tag or a digest, not both.
            "gvenzl/oracle-free@sha256:48a3d9db7fa7c2a2fdbdf5fff7502c93e807349a2d625718fe61668cc3daa844")
            .withUsername("erp")
            .withPassword("erp-test-password")
            .withCopyFileToContainer(
                    MountableFile.forHostPath("db/01-schema.sql"),
                    "/container-entrypoint-initdb.d/01-schema.sql");

    static final class MutableClock extends Clock {
        volatile Duration offset = Duration.ZERO;

        @Override
        public Instant instant() {
            return Instant.now().plus(offset);
        }

        @Override
        public ZoneId getZone() {
            return ZoneOffset.UTC;
        }

        @Override
        public Clock withZone(ZoneId zone) {
            return Clock.offset(Clock.system(zone), offset);
        }
    }

    @TestConfiguration
    static class TestClock {
        @Bean
        @Primary
        MutableClock mutableClock() {
            return new MutableClock();
        }
    }

    @Autowired ApplicationContext context;
    @Autowired MutableClock clock;
    @Autowired SeedData seedData;
    @Autowired JdbcClient jdbc;
    @Autowired DataSource dataSource;
    @LocalServerPort int port;

    private MockWebServiceClient client;
    private final List<String> sessions = new ArrayList<>();

    @BeforeEach
    void freshData() {
        client = MockWebServiceClient.createClient(context);
        clock.offset = Duration.ZERO;
        for (String table : List.of("ZPOHIST", "EKPO", "EKKO", "LFA1")) {
            jdbc.sql("DELETE FROM " + table).update();
        }
        seedData.seed();
    }

    @AfterEach
    void logOffAll() throws Exception {
        for (String session : sessions) {
            call("Z_LOGOFF", "SESSION_ID", session);
        }
        sessions.clear();
    }

    // --- locking and sessions

    @Test
    void changeNeedsLock() throws Exception {
        String a = logon("BRIDGE");

        Reply reply = change(a, OPEN, "10", "MENGE", "110", "XREF", "ref-1");

        assertThat(reply.error()).isEqualTo("E ZM 021");
        assertThat(history(a, OPEN).count("ITEM")).isZero();
    }

    @Test
    void secondSessionCannotLock() throws Exception {
        String a = logon("BRIDGE");
        String b = logon("MUELLER");
        assertThat(lock(a, OPEN).error()).isEqualTo("S ZM 000");

        assertThat(lock(b, OPEN).error()).isEqualTo("E ZM 020");
        assertThat(change(b, OPEN, "10", "MENGE", "110", "XREF", "ref-1").error()).isEqualTo("E ZM 021");
        assertThat(call("Z_PO_UNLOCK", "SESSION_ID", b, "EBELN", OPEN).error()).isEqualTo("E ZM 021");
    }

    @Test
    void unlockReleasesLock() throws Exception {
        String a = logon("BRIDGE");
        String b = logon("MUELLER");
        lock(a, OPEN);
        assertThat(lock(a, OPEN).error()).isEqualTo("S ZM 000");

        assertThat(call("Z_PO_UNLOCK", "SESSION_ID", a, "EBELN", OPEN).error()).isEqualTo("S ZM 000");
        assertThat(lock(b, OPEN).error()).isEqualTo("S ZM 000");
    }

    @Test
    void logoffReleasesLock() throws Exception {
        String a = logon("BRIDGE");
        String b = logon("MUELLER");
        lock(a, OPEN);

        assertThat(call("Z_LOGOFF", "SESSION_ID", a).error()).isEqualTo("S ZM 000");

        assertThat(lock(b, OPEN).error()).isEqualTo("S ZM 000");
    }

    @Test
    void lateChangeAfterLogoffIsRefused() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        call("Z_LOGOFF", "SESSION_ID", a);

        Reply reply = change(a, OPEN, "10", "MENGE", "110", "XREF", "late");

        assertThat(reply.error()).isEqualTo("E ZM 002");
        assertThat(history(logon("BRIDGE"), OPEN).count("ITEM")).isZero();
        assertThat(call("Z_LOGOFF", "SESSION_ID", a).error()).isEqualTo("E ZM 002");
    }

    @Test
    void logoffWaitsForRunningRequest() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        CompletableFuture<Reply> change;
        CompletableFuture<Reply> logoff;

        // Holding the order's row in the database keeps the change request running.
        try (Connection blocker = dataSource.getConnection()) {
            blocker.setAutoCommit(false);
            try (var statement = blocker.createStatement()) {
                statement.execute("SELECT * FROM EKKO WHERE EBELN = '" + OPEN + "' FOR UPDATE");
            }
            change = async("Z_PO_CHANGE",
                    "SESSION_ID", a, "EBELN", OPEN, "EBELP", "10", "MENGE", "110", "XREF", "slow");
            awaitBlockedDatabaseSession();
            logoff = async("Z_LOGOFF", "SESSION_ID", a);

            Thread.sleep(500);
            assertThat(change).isNotDone();
            assertThat(logoff).isNotDone();
            // While the request runs, the session keeps its lock, however long it takes.
            clock.offset = Duration.ofMinutes(6);
            assertThat(lock(logon("MUELLER"), OPEN).error()).isEqualTo("E ZM 020");
            clock.offset = Duration.ZERO;
            blocker.rollback();
        }

        assertThat(change.get(30, TimeUnit.SECONDS).error()).isEqualTo("S ZM 000");
        assertThat(logoff.get(30, TimeUnit.SECONDS).error()).isEqualTo("S ZM 000");
        assertThat(history(logon("BRIDGE"), OPEN).count("ITEM")).isEqualTo(1);
    }

    @Test
    void requestQueuedBehindLogoffIsRefused() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        ReentrantLock mutex = mutexOf(a);
        CompletableFuture<Reply> change;
        CompletableFuture<Reply> logoff;
        CompletableFuture<Reply> queued;

        try (Connection blocker = dataSource.getConnection()) {
            blocker.setAutoCommit(false);
            try (var statement = blocker.createStatement()) {
                statement.execute("SELECT * FROM EKKO WHERE EBELN = '" + OPEN + "' FOR UPDATE");
            }
            change = async("Z_PO_CHANGE",
                    "SESSION_ID", a, "EBELN", OPEN, "EBELP", "10", "MENGE", "110", "XREF", "slow");
            awaitBlockedDatabaseSession();
            // Both find the session still there and wait for it, the logoff first.
            logoff = async("Z_LOGOFF", "SESSION_ID", a);
            awaitQueued(mutex, 1);
            queued = async("Z_PO_LOCK", "SESSION_ID", a, "EBELN", OPEN);
            awaitQueued(mutex, 2);
            blocker.rollback();
        }

        assertThat(change.get(30, TimeUnit.SECONDS).error()).isEqualTo("S ZM 000");
        assertThat(logoff.get(30, TimeUnit.SECONDS).error()).isEqualTo("S ZM 000");
        assertThat(queued.get(30, TimeUnit.SECONDS).error()).isEqualTo("E ZM 002");
        // The ended session took no lock, so another one can.
        assertThat(lock(logon("MUELLER"), OPEN).error()).isEqualTo("S ZM 000");
    }

    @Test
    void idleSessionExpiresAndReleasesItsLocks() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);

        clock.offset = Duration.ofMinutes(4);
        String b = logon("MUELLER");
        assertThat(lock(b, OPEN).error()).isEqualTo("E ZM 020");

        clock.offset = Duration.ofMinutes(6);
        assertThat(lock(b, OPEN).error()).isEqualTo("S ZM 000");
        assertThat(change(a, OPEN, "10", "MENGE", "110", "XREF", "late").error()).isEqualTo("E ZM 002");
    }

    @Test
    void everyRequestRestartsTheIdleTime() throws Exception {
        String a = logon("BRIDGE");
        clock.offset = Duration.ofMinutes(4);
        lock(a, OPEN);
        clock.offset = Duration.ofMinutes(8);

        assertThat(call("Z_PO_READ", "SESSION_ID", a, "EBELN", OPEN).error()).isEqualTo("S ZM 000");
    }

    @Test
    void badLoginAndUnknownSessionAreRefused() throws Exception {
        Reply wrong = call("Z_LOGON", "USER", "BRIDGE", "PASSWORD", "nope");
        assertThat(wrong.error()).isEqualTo("E ZM 001");
        assertThat(wrong.count("SESSION_ID")).isZero();
        assertThat(call("Z_LOGON", "USER", "NOBODY", "PASSWORD", "nope").error()).isEqualTo("E ZM 001");

        assertThat(call("Z_PO_READ", "SESSION_ID", "made-up", "EBELN", OPEN).error()).isEqualTo("E ZM 002");
        assertThat(call("Z_PO_LIST", "SESSION_ID", "made-up").error()).isEqualTo("E ZM 002");
    }

    // --- changes

    @Test
    void changeWritesHistoryAndCounterTogether() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        String oldDate = read(a, OPEN).text("ITEM[1]/EINDT");
        String newDate = today().plusDays(100).format(BASIC_ISO_DATE);

        Reply reply = change(a, OPEN, "00010", "EINDT", newDate, "XREF", "change-1");

        assertThat(reply.text("CHGCNT")).isEqualTo("1");
        assertThat(read(a, OPEN).text("HEADER/CHGCNT")).isEqualTo("1");
        assertThat(read(a, OPEN).text("ITEM[1]/EINDT")).isEqualTo(newDate);
        Reply history = history(a, OPEN);
        assertThat(history.count("ITEM")).isEqualTo(1);
        assertThat(history.text("ITEM/EBELP")).isEqualTo("00010");
        assertThat(history.text("ITEM/FIELD")).isEqualTo("EINDT");
        assertThat(history.text("ITEM/OLDVAL")).isEqualTo(oldDate);
        assertThat(history.text("ITEM/NEWVAL")).isEqualTo(newDate);
        assertThat(history.text("ITEM/UNAME")).isEqualTo("BRIDGE");
        assertThat(history.text("ITEM/XREF")).isEqualTo("change-1");
        assertThat(history.text("ITEM/CHANGED_AT")).matches("\\d{14}");
    }

    @Test
    void dateAndQuantityTogetherRaiseTheCounterOnce() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        String newDate = today().plusDays(100).format(BASIC_ISO_DATE);

        Reply reply = change(a, OPEN, "10", "EINDT", newDate, "MENGE", "120", "XREF", "both");

        assertThat(reply.text("CHGCNT")).isEqualTo("1");
        Reply history = history(a, OPEN);
        assertThat(history.count("ITEM")).isEqualTo(2);
        assertThat(history.text("ITEM[2]/FIELD")).isEqualTo("MENGE");
        assertThat(history.text("ITEM[2]/OLDVAL")).isEqualTo("100.000");
        assertThat(history.text("ITEM[2]/NEWVAL")).isEqualTo("120.000");
    }

    @Test
    void failedHistoryWriteLeavesTheOrderUnchanged() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        jdbc.sql("ALTER TABLE ZPOHIST ADD CONSTRAINT ZPOHIST_TEST CHECK (XREF <> 'boom')").update();
        try {
            HttpResponse<String> response = post("Z_PO_CHANGE",
                    "SESSION_ID", a, "EBELN", OPEN, "EBELP", "10", "MENGE", "110", "XREF", "boom");

            assertThat(response.statusCode()).isEqualTo(500);
            assertThat(read(a, OPEN).text("HEADER/CHGCNT")).isEqualTo("0");
            assertThat(read(a, OPEN).text("ITEM[1]/MENGE")).isEqualTo("100.000");
        } finally {
            jdbc.sql("ALTER TABLE ZPOHIST DROP CONSTRAINT ZPOHIST_TEST").update();
        }
    }

    @Test
    void repeatedXrefIsAccepted() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);

        change(a, OPEN, "10", "MENGE", "110", "XREF", "same");
        Reply second = change(a, OPEN, "10", "MENGE", "110", "XREF", "same");

        assertThat(second.error()).isEqualTo("S ZM 000");
        assertThat(second.text("CHGCNT")).isEqualTo("2");
        assertThat(history(a, OPEN).count("ITEM[XREF='same']")).isEqualTo(2);
    }

    @Test
    void quantityBelowReceived() throws Exception {
        String a = logon("BRIDGE");
        lock(a, PARTLY);

        HttpResponse<String> response = post("Z_PO_CHANGE",
                "SESSION_ID", a, "EBELN", PARTLY, "EBELP", "10", "MENGE", "199.999", "XREF", "low");

        assertThat(response.statusCode()).isEqualTo(200);
        assertThat(response.body()).containsPattern("TYPE>E<").containsPattern("NUMBER>042<");
        assertThat(history(a, PARTLY).count("ITEM")).isZero();
        assertThat(read(a, PARTLY).text("HEADER/CHGCNT")).isEqualTo("0");
        assertThat(change(a, PARTLY, "10", "MENGE", "200", "XREF", "equal").error()).isEqualTo("S ZM 000");
    }

    @Test
    void unknownOrderUnknownLineAndClosedOrderAreRefused() throws Exception {
        String a = logon("BRIDGE");
        assertThat(lock(a, "4599999999").error()).isEqualTo("E ZM 010");
        assertThat(read(a, "4599999999").error()).isEqualTo("E ZM 010");
        assertThat(history(a, "4599999999").error()).isEqualTo("E ZM 010");
        assertThat(change(a, "4599999999", "10", "MENGE", "1", "XREF", "x").error()).isEqualTo("E ZM 010");

        lock(a, OPEN);
        assertThat(change(a, OPEN, "990", "MENGE", "1", "XREF", "x").error()).isEqualTo("E ZM 011");

        lock(a, CLOSED);
        assertThat(change(a, CLOSED, "10", "MENGE", "9999", "XREF", "x").error()).isEqualTo("E ZM 030");
    }

    @Test
    void invalidRequestIsASoapFault() throws Exception {
        String a = logon("BRIDGE");
        lock(a, OPEN);
        String tooLong = "x".repeat(37);
        List<String[]> invalid = List.of(
                new String[] {"MENGE", "1", "XREF", tooLong},
                new String[] {"XREF", "nothing-to-change"},
                new String[] {"MENGE", "0", "XREF", "x"},
                new String[] {"MENGE", "1.0001", "XREF", "x"},
                new String[] {"EINDT", "2027-01-01", "XREF", "x"});

        for (String[] fields : invalid) {
            List<String> all = new ArrayList<>(List.of("SESSION_ID", a, "EBELN", OPEN, "EBELP", "10"));
            all.addAll(List.of(fields));
            HttpResponse<String> response = post("Z_PO_CHANGE", all.toArray(String[]::new));
            assertThat(response.statusCode()).as(String.join(" ", fields)).isEqualTo(500);
            assertThat(response.body()).contains("Fault");
        }
        assertThat(history(a, OPEN).count("ITEM")).isZero();
    }

    // --- reading

    @Test
    void formats() throws Exception {
        String a = logon("BRIDGE");

        Reply order = read(a, OPEN);

        assertThat(order.text("HEADER/EBELN")).isEqualTo(OPEN);
        assertThat(order.text("HEADER/NAME1")).isEqualTo("Nordwind Metall");
        assertThat(order.text("HEADER/STATUS")).isEqualTo("O");
        assertThat(order.text("ITEM[1]/EBELP")).isEqualTo("00010");
        assertThat(order.text("ITEM[1]/TXZ01")).isEqualTo("M8 steel bolts");
        assertThat(order.text("ITEM[1]/MENGE")).isEqualTo("100.000");
        assertThat(order.text("ITEM[1]/WEMNG")).isEqualTo("0.000");
        assertThat(order.text("ITEM[1]/MEINS")).isEqualTo("PC");
        assertThat(order.text("ITEM[1]/EINDT")).matches("\\d{8}");
    }

    @Test
    void listShowsEarliestDateAndSaysWhenThereIsMore() throws Exception {
        String a = logon("BRIDGE");

        Reply all = call("Z_PO_LIST", "SESSION_ID", a);
        assertThat(all.count("ITEM")).isEqualTo(30);
        assertThat(all.text("MORE")).isEmpty();
        String earliest = read(a, OPEN).all("ITEM/EINDT").stream().sorted().findFirst().orElseThrow();
        assertThat(all.text("ITEM[EBELN='" + OPEN + "']/EINDT")).isEqualTo(earliest);

        Reply some = call("Z_PO_LIST", "SESSION_ID", a, "MAXROWS", "7");
        assertThat(some.count("ITEM")).isEqualTo(7);
        assertThat(some.text("ITEM[1]/EBELN")).isEqualTo("4500004700");
        assertThat(some.text("MORE")).isEqualTo("X");

        assertThat(call("Z_PO_LIST", "SESSION_ID", a, "MAXROWS", "30").text("MORE")).isEmpty();
    }

    @Test
    void listFilters() throws Exception {
        String a = logon("BRIDGE");

        Reply byName = call("Z_PO_LIST", "SESSION_ID", a, "NAME1", "MÜLLER &amp; söhne");
        assertThat(byName.count("ITEM")).isEqualTo(5);
        assertThat(byName.all("ITEM/NAME1")).containsOnly("Müller & Söhne Metallbau");

        String supplier = byName.text("ITEM[1]/LIFNR");
        assertThat(call("Z_PO_LIST", "SESSION_ID", a, "LIFNR", supplier).count("ITEM")).isEqualTo(5);
        assertThat(call("Z_PO_LIST", "SESSION_ID", a, "STATUS", "P").count("ITEM")).isEqualTo(6);
        assertThat(call("Z_PO_LIST", "SESSION_ID", a, "NAME1", "%").count("ITEM")).isZero();

        String date = call("Z_PO_LIST", "SESSION_ID", a).text("ITEM[1]/EINDT");
        Reply onDate = call("Z_PO_LIST", "SESSION_ID", a, "EINDT_FROM", date, "EINDT_TO", date);
        assertThat(onDate.all("ITEM/EINDT")).isNotEmpty().containsOnly(date);
    }

    // --- seed and contract

    @Test
    void seedIsRelativeToToday() {
        jdbc.sql("DELETE FROM ZPOHIST").update();
        jdbc.sql("DELETE FROM EKPO").update();
        jdbc.sql("DELETE FROM EKKO").update();
        jdbc.sql("DELETE FROM LFA1").update();
        clock.offset = Duration.ofDays(400);

        seedData.seed();
        seedData.seed(); // does nothing when orders exist

        List<LocalDate> dates = jdbc.sql("SELECT EINDT FROM EKPO").query(LocalDate.class).list();
        assertThat(dates).allSatisfy(date -> assertThat(date)
                .isBetween(today().plusDays(5), today().plusDays(90)));
        assertThat(strings("SELECT EBELN FROM EKKO ORDER BY EBELN"))
                .hasSize(30).startsWith("4500004700").endsWith("4500004729").doesNotHaveDuplicates();
        assertThat(strings("SELECT NAME1 FROM LFA1"))
                .hasSize(6).contains("Müller & Söhne Metallbau", "Nordwind Metall");
        assertThat(strings("SELECT STATUS || COUNT(*) FROM EKKO GROUP BY STATUS"))
                .containsExactlyInAnyOrder("O20", "P6", "C4");
        assertThat(strings("SELECT DISTINCT TO_CHAR(COUNT(*)) FROM EKPO GROUP BY EBELN"))
                .containsExactlyInAnyOrder("1", "2", "3", "4");
        // Received quantities agree with the order status.
        assertThat(strings("""
                SELECT k.STATUS || CASE WHEN SUM(p.WEMNG) = 0 THEN ' none'
                                        WHEN SUM(p.WEMNG) = SUM(p.MENGE) THEN ' all' ELSE ' some' END
                FROM EKKO k JOIN EKPO p ON p.EBELN = k.EBELN GROUP BY k.EBELN, k.STATUS"""))
                .containsOnly("O none", "P some", "C all");
    }

    @Test
    void wsdlDescribesAllOperations() throws Exception {
        HttpResponse<String> response = HttpClient.newHttpClient().send(
                HttpRequest.newBuilder(URI.create(url("/ws/po.wsdl"))).build(),
                HttpResponse.BodyHandlers.ofString());

        assertThat(response.statusCode()).isEqualTo(200);
        Document wsdl = parse(response.body());
        NodeList operations = (NodeList) XPathFactory.newInstance().newXPath().evaluate(
                "//*[local-name()='portType']/*[local-name()='operation']"
                        + "[*[local-name()='input']][*[local-name()='output']]/@name",
                wsdl, XPathConstants.NODESET);
        List<String> names = new ArrayList<>();
        for (int i = 0; i < operations.getLength(); i++) {
            names.add(operations.item(i).getNodeValue());
        }
        assertThat(names).containsExactlyInAnyOrder("Z_LOGON", "Z_LOGOFF", "Z_PO_LIST", "Z_PO_READ",
                "Z_PO_LOCK", "Z_PO_UNLOCK", "Z_PO_CHANGE", "Z_PO_HISTORY");
        // The address is the one the client used to fetch the WSDL.
        assertThat(response.body()).contains("location=\"" + url("/ws") + "\"");
    }

    // --- helpers

    /** The payload of one response. Paths are relative to its root element. */
    record Reply(Document document) {

        String error() {
            return text("RETURN/TYPE") + " " + text("RETURN/ID") + " " + text("RETURN/NUMBER");
        }

        String text(String path) {
            List<String> found = all(path);
            assertThat(found).as(path).isNotEmpty();
            return found.getFirst();
        }

        int count(String path) {
            return all(path).size();
        }

        List<String> all(String path) {
            try {
                String expression = "/*/" + path.replaceAll("(?<![A-Za-z0-9_'-])([A-Z][A-Z0-9_]+)(?![A-Za-z0-9_'])",
                        "*[local-name()='$1']");
                NodeList nodes = (NodeList) XPathFactory.newInstance().newXPath()
                        .evaluate(expression, document, XPathConstants.NODESET);
                List<String> values = new ArrayList<>();
                for (int i = 0; i < nodes.getLength(); i++) {
                    values.add(nodes.item(i).getTextContent());
                }
                return values;
            } catch (Exception e) {
                throw new IllegalStateException(path, e);
            }
        }
    }

    private static String payload(String operation, String... fields) {
        StringBuilder xml = new StringBuilder("<e:" + operation + " xmlns:e=\"" + NS + "\">");
        for (int i = 0; i < fields.length; i += 2) {
            xml.append("<e:").append(fields[i]).append('>').append(fields[i + 1])
                    .append("</e:").append(fields[i]).append('>');
        }
        return xml.append("</e:").append(operation).append('>').toString();
    }

    private Reply call(String operation, String... fields) throws Exception {
        DOMResult result = new DOMResult();
        client.sendRequest(RequestCreators.withPayload(new StringSource(payload(operation, fields))))
                .andExpect(ResponseMatchers.validPayload(new ClassPathResource("po.xsd")))
                .andExpect((request, response) -> {
                    try {
                        TransformerFactory.newInstance().newTransformer()
                                .transform(response.getPayloadSource(), result);
                    } catch (TransformerException e) {
                        throw new AssertionError(e);
                    }
                });
        return new Reply((Document) result.getNode());
    }

    private CompletableFuture<Reply> async(String operation, String... fields) {
        // A thread each: a request that waits must not keep the next one from starting.
        return CompletableFuture.supplyAsync(() -> {
            try {
                return call(operation, fields);
            } catch (Exception e) {
                throw new IllegalStateException(e);
            }
        }, task -> new Thread(task).start());
    }

    /** The lock that makes a session run one request at a time. */
    private ReentrantLock mutexOf(String sessionId) {
        Map<?, ?> all = (Map<?, ?>) ReflectionTestUtils.getField(context.getBean(SessionRegistry.class), "sessions");
        return (ReentrantLock) ReflectionTestUtils.getField(all.get(sessionId), "mutex");
    }

    private void awaitQueued(ReentrantLock mutex, int requests) throws Exception {
        for (int attempt = 0; attempt < 100; attempt++) {
            if (mutex.getQueueLength() == requests) {
                return;
            }
            Thread.sleep(100);
        }
        throw new TimeoutException(requests + " requests did not queue for the session");
    }

    /** Waits until a request is stuck behind a row lock in the database. */
    private void awaitBlockedDatabaseSession() throws Exception {
        try (Connection system = DriverManager.getConnection(
                ORACLE.getJdbcUrl(), "system", ORACLE.getPassword());
                var statement = system.createStatement()) {
            for (int attempt = 0; attempt < 100; attempt++) {
                try (var rows = statement.executeQuery(
                        "SELECT COUNT(*) FROM v$session WHERE username = 'ERP' AND blocking_session IS NOT NULL")) {
                    rows.next();
                    if (rows.getInt(1) > 0) {
                        return;
                    }
                }
                Thread.sleep(100);
            }
        }
        throw new TimeoutException("No request is waiting for the database");
    }

    private HttpResponse<String> post(String operation, String... fields) throws Exception {
        String envelope = "<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
                + payload(operation, fields) + "</s:Body></s:Envelope>";
        return HttpClient.newHttpClient().send(
                HttpRequest.newBuilder(URI.create(url("/ws")))
                        .header("Content-Type", "text/xml; charset=utf-8")
                        .header("SOAPAction", "\"\"")
                        .POST(HttpRequest.BodyPublishers.ofString(envelope))
                        .build(),
                HttpResponse.BodyHandlers.ofString());
    }

    private String url(String path) {
        return "http://localhost:" + port + path;
    }

    private static Document parse(String xml) throws Exception {
        DocumentBuilderFactory factory = DocumentBuilderFactory.newInstance();
        factory.setNamespaceAware(true);
        return factory.newDocumentBuilder().parse(new InputSource(new StringReader(xml)));
    }

    private String logon(String user) throws Exception {
        String session = call("Z_LOGON", "USER", user, "PASSWORD", user.toLowerCase() + "-test-password")
                .text("SESSION_ID");
        sessions.add(session);
        return session;
    }

    private Reply lock(String session, String order) throws Exception {
        return call("Z_PO_LOCK", "SESSION_ID", session, "EBELN", order);
    }

    private Reply read(String session, String order) throws Exception {
        return call("Z_PO_READ", "SESSION_ID", session, "EBELN", order);
    }

    private Reply history(String session, String order) throws Exception {
        return call("Z_PO_HISTORY", "SESSION_ID", session, "EBELN", order);
    }

    /** Fields must be given in the order of the schema: EINDT, MENGE, XREF. */
    private Reply change(String session, String order, String line, String... fields) throws Exception {
        List<String> all = new ArrayList<>(List.of("SESSION_ID", session, "EBELN", order, "EBELP", line));
        all.addAll(List.of(fields));
        return call("Z_PO_CHANGE", all.toArray(String[]::new));
    }

    private LocalDate today() {
        return LocalDate.now(clock);
    }

    private List<String> strings(String sql) {
        return jdbc.sql(sql).query(String.class).list();
    }
}
