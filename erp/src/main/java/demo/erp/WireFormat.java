package demo.erp;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;

/** How values look on the wire and in the change history. */
final class WireFormat {

    private static final DateTimeFormatter TIMESTAMP = DateTimeFormatter.ofPattern("yyyyMMddHHmmss");

    private WireFormat() {
    }

    static String date(LocalDate date) {
        return date.format(DateTimeFormatter.BASIC_ISO_DATE);
    }

    static LocalDate date(String text) {
        return text == null ? null : LocalDate.parse(text, DateTimeFormatter.BASIC_ISO_DATE);
    }

    static String timestamp(LocalDateTime time) {
        return time.format(TIMESTAMP);
    }

    static String quantity(BigDecimal quantity) {
        return quantity.setScale(3).toPlainString();
    }

    static String line(int line) {
        return "%05d".formatted(line);
    }
}
