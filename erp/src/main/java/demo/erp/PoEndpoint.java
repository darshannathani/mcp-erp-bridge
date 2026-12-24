package demo.erp;

import java.math.BigDecimal;
import java.util.List;
import java.util.function.Consumer;
import javax.xml.parsers.DocumentBuilderFactory;
import javax.xml.parsers.ParserConfigurationException;
import org.springframework.ws.server.endpoint.annotation.Endpoint;
import org.springframework.ws.server.endpoint.annotation.PayloadRoot;
import org.springframework.ws.server.endpoint.annotation.RequestPayload;
import org.springframework.ws.server.endpoint.annotation.ResponsePayload;
import org.w3c.dom.Document;
import org.w3c.dom.Element;
import org.w3c.dom.Node;

/** The SOAP operations of {@code po.xsd}. Requests are validated against it before they arrive here. */
@Endpoint
class PoEndpoint {

    static final String NAMESPACE = "urn:demo-erp:po:v1";

    private final SessionRegistry sessions;
    private final PoRepository orders;

    PoEndpoint(SessionRegistry sessions, PoRepository orders) {
        this.sessions = sessions;
        this.orders = orders;
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_LOGON")
    @ResponsePayload
    Element logon(@RequestPayload Element request) {
        return respond(request, response -> add(response, "SESSION_ID",
                sessions.logon(value(request, "USER"), value(request, "PASSWORD"))));
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_LOGOFF")
    @ResponsePayload
    Element logoff(@RequestPayload Element request) {
        return respond(request, response -> sessions.logoff(value(request, "SESSION_ID")));
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_LIST")
    @ResponsePayload
    Element list(@RequestPayload Element request) {
        return inSession(request, (session, response) -> {
            var filter = new PoRepository.Filter(
                    optional(request, "LIFNR"),
                    optional(request, "NAME1"),
                    optional(request, "STATUS"),
                    WireFormat.date(optional(request, "EINDT_FROM")),
                    WireFormat.date(optional(request, "EINDT_TO")));
            String maxRows = optional(request, "MAXROWS");
            long limit = maxRows == null ? Integer.MAX_VALUE : Long.parseLong(maxRows.strip());
            // One row more than asked for shows whether there are more.
            List<PoRepository.OrderSummary> found = orders.list(filter, limit + 1);
            found.stream().limit(limit).forEach(order -> {
                Element item = add(response, "ITEM");
                add(item, "EBELN", order.ebeln());
                add(item, "LIFNR", order.lifnr());
                add(item, "NAME1", order.name1());
                add(item, "STATUS", order.status());
                add(item, "EINDT", WireFormat.date(order.eindt()));
            });
            add(response, "MORE", found.size() > limit ? "X" : "");
        });
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_READ")
    @ResponsePayload
    Element read(@RequestPayload Element request) {
        return inSession(request, (session, response) -> {
            var order = orders.header(value(request, "EBELN"));
            Element header = add(response, "HEADER");
            add(header, "EBELN", order.ebeln());
            add(header, "LIFNR", order.lifnr());
            add(header, "NAME1", order.name1());
            add(header, "STATUS", order.status());
            add(header, "CHGCNT", Integer.toString(order.chgcnt()));
            orders.lines(order.ebeln()).forEach(line -> {
                Element item = add(response, "ITEM");
                add(item, "EBELP", WireFormat.line(line.ebelp()));
                add(item, "TXZ01", line.txz01());
                add(item, "MENGE", WireFormat.quantity(line.menge()));
                add(item, "WEMNG", WireFormat.quantity(line.wemng()));
                add(item, "MEINS", line.meins());
                add(item, "EINDT", WireFormat.date(line.eindt()));
            });
        });
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_LOCK")
    @ResponsePayload
    Element lock(@RequestPayload Element request) {
        return inSession(request, (session, response) ->
                session.lock(orders.header(value(request, "EBELN")).ebeln()));
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_UNLOCK")
    @ResponsePayload
    Element unlock(@RequestPayload Element request) {
        return inSession(request, (session, response) ->
                session.unlock(orders.header(value(request, "EBELN")).ebeln()));
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_CHANGE")
    @ResponsePayload
    Element change(@RequestPayload Element request) {
        return inSession(request, (session, response) -> {
            String ebeln = orders.header(value(request, "EBELN")).ebeln();
            session.requireLock(ebeln);
            String quantity = optional(request, "MENGE");
            int counter = orders.change(
                    ebeln,
                    Integer.parseInt(value(request, "EBELP")),
                    WireFormat.date(optional(request, "EINDT")),
                    quantity == null ? null : new BigDecimal(quantity.strip()),
                    value(request, "XREF"),
                    session.user());
            add(response, "CHGCNT", Integer.toString(counter));
        });
    }

    @PayloadRoot(namespace = NAMESPACE, localPart = "Z_PO_HISTORY")
    @ResponsePayload
    Element history(@RequestPayload Element request) {
        return inSession(request, (session, response) -> {
            String ebeln = orders.header(value(request, "EBELN")).ebeln();
            orders.history(ebeln).forEach(entry -> {
                Element item = add(response, "ITEM");
                add(item, "EBELP", WireFormat.line(entry.ebelp()));
                add(item, "FIELD", entry.field());
                add(item, "OLDVAL", entry.oldval());
                add(item, "NEWVAL", entry.newval());
                add(item, "UNAME", entry.uname());
                add(item, "XREF", entry.xref());
                add(item, "CHANGED_AT", WireFormat.timestamp(entry.changedAt()));
            });
        });
    }

    private interface SessionRequest {
        void handle(SessionRegistry.Session session, Element response);
    }

    private Element inSession(Element request, SessionRequest handler) {
        return respond(request, response -> sessions.run(value(request, "SESSION_ID"), session -> {
            handler.handle(session, response);
            return null;
        }));
    }

    /** Builds the response: RETURN, then what the body adds; after a business error, RETURN alone. */
    private static Element respond(Element request, Consumer<Element> body) {
        String name = request.getLocalName() + "Response";
        Element response = newResponse(name, "S", "000", "");
        try {
            body.accept(response);
            return response;
        } catch (ErpError error) {
            return newResponse(name, "E", error.code.number, error.code.message);
        }
    }

    private static Element newResponse(String name, String type, String number, String message) {
        Document document;
        try {
            document = DocumentBuilderFactory.newInstance().newDocumentBuilder().newDocument();
        } catch (ParserConfigurationException e) {
            throw new IllegalStateException(e);
        }
        Element response = document.createElementNS(NAMESPACE, name);
        document.appendChild(response);
        Element result = add(response, "RETURN");
        add(result, "TYPE", type);
        add(result, "ID", "ZM");
        add(result, "NUMBER", number);
        add(result, "MESSAGE", message);
        return response;
    }

    private static Element add(Element parent, String name) {
        Element child = parent.getOwnerDocument().createElementNS(NAMESPACE, name);
        parent.appendChild(child);
        return child;
    }

    private static void add(Element parent, String name, String text) {
        add(parent, name).setTextContent(text);
    }

    /** The text of a field the schema requires. */
    private static String value(Element request, String name) {
        for (Node child = request.getFirstChild(); child != null; child = child.getNextSibling()) {
            if (name.equals(child.getLocalName()) && NAMESPACE.equals(child.getNamespaceURI())) {
                return child.getTextContent();
            }
        }
        return "";
    }

    /** The text of an optional field, or null if it is missing or empty. */
    private static String optional(Element request, String name) {
        String text = value(request, name);
        return text.isEmpty() ? null : text;
    }
}
