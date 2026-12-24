package demo.erp;

import java.math.BigDecimal;
import java.time.Clock;
import java.time.LocalDate;
import java.util.List;
import org.springframework.beans.factory.SmartInitializingSingleton;
import org.springframework.jdbc.core.simple.JdbcClient;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

/**
 * Invented suppliers and orders, written into an empty database with delivery dates relative to that
 * day. Runs before the web server accepts requests.
 */
@Component
class SeedData implements SmartInitializingSingleton {

    private record Article(String text, String unit) {
    }

    private static final List<String> SUPPLIERS = List.of(
            "Müller & Söhne Metallbau",
            "Kestrel Fasteners",
            "Larkspur Polymers",
            "Bluefjord Packaging",
            "Tallgrass Electrics",
            "Nordwind Metall");

    private static final List<Article> ARTICLES = List.of(
            new Article("Steel sheet 2 mm", "PC"),
            new Article("Copper cable 3 x 1.5 mm2", "M"),
            new Article("Cardboard box 400 x 300", "PC"),
            new Article("M8 steel bolts", "PC"),
            new Article("Polyethylene granulate", "KG"),
            new Article("Aluminium profile 40 x 40", "M"),
            new Article("Rubber gasket 50 mm", "PC"),
            new Article("Welding wire 1.0 mm", "KG"));

    private static final int[] QUANTITIES = {500, 100, 250, 40, 1000};

    private static final int ORDERS = 30;
    private static final int OPEN_ORDERS = 20;
    private static final int PARTLY_RECEIVED_ORDERS = 6;

    private final JdbcClient jdbc;
    private final TransactionTemplate transaction;
    private final Clock clock;

    SeedData(JdbcClient jdbc, TransactionTemplate transaction, Clock clock) {
        this.jdbc = jdbc;
        this.transaction = transaction;
        this.clock = clock;
    }

    @Override
    public void afterSingletonsInstantiated() {
        seed();
    }

    /** Does nothing if there are orders already. */
    void seed() {
        transaction.executeWithoutResult(status -> {
            if (jdbc.sql("SELECT COUNT(*) FROM EKKO").query(Integer.class).single() == 0) {
                insertSuppliers();
                LocalDate today = LocalDate.now(clock);
                for (int order = 0; order < ORDERS; order++) {
                    insertOrder(order, today);
                }
            }
        });
    }

    private void insertSuppliers() {
        for (int i = 0; i < SUPPLIERS.size(); i++) {
            jdbc.sql("INSERT INTO LFA1 (LIFNR, NAME1) VALUES (?, ?)")
                    .params(supplierNumber(i), SUPPLIERS.get(i))
                    .update();
        }
    }

    private void insertOrder(int order, LocalDate today) {
        String ebeln = Long.toString(4_500_004_700L + order);
        String status = order < OPEN_ORDERS ? "O" : order < OPEN_ORDERS + PARTLY_RECEIVED_ORDERS ? "P" : "C";
        jdbc.sql("INSERT INTO EKKO (EBELN, LIFNR, STATUS) VALUES (?, ?, ?)")
                .params(ebeln, supplierNumber(order % SUPPLIERS.size()), status)
                .update();
        int lines = 1 + order % 4;
        for (int line = 0; line < lines; line++) {
            Article article = ARTICLES.get((order + line) % ARTICLES.size());
            BigDecimal quantity = BigDecimal.valueOf(QUANTITIES[(order + line) % QUANTITIES.length]);
            BigDecimal received = switch (status) {
                case "C" -> quantity;
                case "P" -> line == 0 ? quantity.multiply(new BigDecimal("0.4")) : BigDecimal.ZERO;
                default -> BigDecimal.ZERO;
            };
            // 5 to 90 days ahead
            LocalDate delivery = today.plusDays(5 + (order * 13 + line * 7) % 86);
            jdbc.sql("INSERT INTO EKPO (EBELN, EBELP, TXZ01, MENGE, WEMNG, MEINS, EINDT) VALUES (?, ?, ?, ?, ?, ?, ?)")
                    .params(ebeln, 10 * (line + 1), article.text(), quantity, received, article.unit(), delivery)
                    .update();
        }
    }

    private static String supplierNumber(int index) {
        return Integer.toString(100_001 + index);
    }
}
