package demo.erp;

import demo.erp.ErpError.Code;
import java.math.BigDecimal;
import java.time.Clock;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneOffset;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.List;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.annotation.Transactional;

/** Reads and changes purchase orders. */
@Repository
class PoRepository {

    record OrderSummary(String ebeln, String lifnr, String name1, String status, LocalDate eindt) {
    }

    record OrderHeader(String ebeln, String lifnr, String name1, String status, int chgcnt) {
    }

    record OrderLine(int ebelp, String txz01, BigDecimal menge, BigDecimal wemng, String meins, LocalDate eindt) {
    }

    record HistoryEntry(int ebelp, String field, String oldval, String newval, String uname, String xref,
            LocalDateTime changedAt) {
    }

    /** Search criteria; a null field does not restrict the result. */
    record Filter(String lifnr, String name1, String status, LocalDate eindtFrom, LocalDate eindtTo) {
    }

    private final JdbcClient jdbc;
    private final Clock clock;

    PoRepository(JdbcClient jdbc, Clock clock) {
        this.jdbc = jdbc;
        this.clock = clock;
    }

    /** Matching orders by number. EINDT is the earliest delivery date of an order's lines. */
    List<OrderSummary> list(Filter filter, long maxRows) {
        StringBuilder where = new StringBuilder(" WHERE 1 = 1");
        StringBuilder having = new StringBuilder(" HAVING 1 = 1");
        List<Object> params = new ArrayList<>();
        if (filter.lifnr() != null) {
            where.append(" AND k.LIFNR = ?");
            params.add(filter.lifnr());
        }
        if (filter.name1() != null) {
            where.append(" AND INSTR(LOWER(s.NAME1), LOWER(?)) > 0");
            params.add(filter.name1());
        }
        if (filter.status() != null) {
            where.append(" AND k.STATUS = ?");
            params.add(filter.status());
        }
        if (filter.eindtFrom() != null) {
            having.append(" AND MIN(p.EINDT) >= ?");
            params.add(filter.eindtFrom());
        }
        if (filter.eindtTo() != null) {
            having.append(" AND MIN(p.EINDT) <= ?");
            params.add(filter.eindtTo());
        }
        params.add(maxRows);
        return jdbc.sql("SELECT k.EBELN, k.LIFNR, s.NAME1, k.STATUS, MIN(p.EINDT) AS EINDT"
                        + " FROM EKKO k JOIN LFA1 s ON s.LIFNR = k.LIFNR JOIN EKPO p ON p.EBELN = k.EBELN"
                        + where
                        + " GROUP BY k.EBELN, k.LIFNR, s.NAME1, k.STATUS"
                        + having
                        + " ORDER BY k.EBELN FETCH FIRST ? ROWS ONLY")
                .params(params)
                .query(OrderSummary.class)
                .list();
    }

    OrderHeader header(String ebeln) {
        return jdbc.sql("SELECT k.EBELN, k.LIFNR, s.NAME1, k.STATUS, k.CHGCNT"
                        + " FROM EKKO k JOIN LFA1 s ON s.LIFNR = k.LIFNR WHERE k.EBELN = ?")
                .param(ebeln)
                .query(OrderHeader.class)
                .optional()
                .orElseThrow(() -> new ErpError(Code.ORDER_NOT_FOUND));
    }

    List<OrderLine> lines(String ebeln) {
        return jdbc.sql("SELECT EBELP, TXZ01, MENGE, WEMNG, MEINS, EINDT FROM EKPO"
                        + " WHERE EBELN = ? ORDER BY EBELP")
                .param(ebeln)
                .query(OrderLine.class)
                .list();
    }

    List<HistoryEntry> history(String ebeln) {
        return jdbc.sql("SELECT EBELP, FIELD, OLDVAL, NEWVAL, UNAME, XREF, CHANGED_AT AS changedAt FROM ZPOHIST"
                        + " WHERE EBELN = ? ORDER BY ID")
                .param(ebeln)
                .query(HistoryEntry.class)
                .list();
    }

    /**
     * Changes a line's delivery date, quantity or both (null leaves a value alone), raises the order's
     * change counter and writes history, all or nothing.
     *
     * @return the new change counter
     */
    @Transactional
    int change(String ebeln, int ebelp, LocalDate eindt, BigDecimal menge, String xref, String user) {
        if (header(ebeln).status().equals("C")) {
            throw new ErpError(Code.ORDER_CLOSED);
        }
        OrderLine line = lines(ebeln).stream()
                .filter(candidate -> candidate.ebelp() == ebelp)
                .findFirst()
                .orElseThrow(() -> new ErpError(Code.LINE_NOT_FOUND));
        if (menge != null && menge.compareTo(line.wemng()) < 0) {
            throw new ErpError(Code.BELOW_RECEIVED);
        }
        if (eindt != null) {
            jdbc.sql("UPDATE EKPO SET EINDT = ? WHERE EBELN = ? AND EBELP = ?")
                    .params(eindt, ebeln, ebelp)
                    .update();
            writeHistory(ebeln, ebelp, "EINDT", WireFormat.date(line.eindt()), WireFormat.date(eindt), user, xref);
        }
        if (menge != null) {
            jdbc.sql("UPDATE EKPO SET MENGE = ? WHERE EBELN = ? AND EBELP = ?")
                    .params(menge, ebeln, ebelp)
                    .update();
            writeHistory(ebeln, ebelp, "MENGE", WireFormat.quantity(line.menge()), WireFormat.quantity(menge), user, xref);
        }
        jdbc.sql("UPDATE EKKO SET CHGCNT = CHGCNT + 1 WHERE EBELN = ?").param(ebeln).update();
        return header(ebeln).chgcnt();
    }

    private void writeHistory(String ebeln, int ebelp, String field, String oldValue, String newValue, String user,
            String xref) {
        LocalDateTime now = LocalDateTime.ofInstant(clock.instant(), ZoneOffset.UTC).truncatedTo(ChronoUnit.SECONDS);
        jdbc.sql("INSERT INTO ZPOHIST (EBELN, EBELP, FIELD, OLDVAL, NEWVAL, UNAME, XREF, CHANGED_AT)"
                        + " VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
                .params(ebeln, ebelp, field, oldValue, newValue, user, xref, now)
                .update();
    }
}
