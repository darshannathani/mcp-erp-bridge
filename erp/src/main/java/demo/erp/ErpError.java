package demo.erp;

/** A business error, answered in the RETURN block rather than as a SOAP fault. */
final class ErpError extends RuntimeException {

    enum Code {
        BAD_LOGIN("001", "User or password is wrong"),
        SESSION_INVALID("002", "Session is not valid"),
        ORDER_NOT_FOUND("010", "Purchase order not found"),
        LINE_NOT_FOUND("011", "Order line not found"),
        LOCKED_BY_OTHER("020", "Order is locked by another session"),
        LOCK_NOT_HELD("021", "Order is not locked by this session"),
        ORDER_CLOSED("030", "Order is closed"),
        BELOW_RECEIVED("042", "Quantity is below the quantity already received");

        final String number;
        final String message;

        Code(String number, String message) {
            this.number = number;
            this.message = message;
        }
    }

    final Code code;

    ErpError(Code code) {
        super(code.message, null, false, false);
        this.code = code;
    }
}
