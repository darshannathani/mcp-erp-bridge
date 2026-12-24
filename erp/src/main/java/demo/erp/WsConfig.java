package demo.erp;

import java.util.List;
import javax.wsdl.Message;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.io.ClassPathResource;
import org.springframework.ws.config.annotation.WsConfigurer;
import org.springframework.ws.server.EndpointInterceptor;
import org.springframework.ws.soap.server.endpoint.interceptor.PayloadValidatingInterceptor;
import org.springframework.ws.wsdl.wsdl11.ProviderBasedWsdl4jDefinition;
import org.springframework.ws.wsdl.wsdl11.Wsdl11Definition;
import org.springframework.ws.wsdl.wsdl11.provider.AbstractPortTypesProvider;
import org.springframework.ws.wsdl.wsdl11.provider.DefaultMessagesProvider;
import org.springframework.ws.wsdl.wsdl11.provider.InliningXsdSchemaTypesProvider;
import org.springframework.ws.wsdl.wsdl11.provider.Soap11Provider;
import org.springframework.xml.xsd.SimpleXsdSchema;
import org.springframework.xml.xsd.XsdSchema;

/** Publishes the WSDL at {@code /ws/po.wsdl} and rejects requests that do not match the schema. */
@Configuration
class WsConfig implements WsConfigurer {

    @Bean
    XsdSchema poSchema() {
        return new SimpleXsdSchema(new ClassPathResource("po.xsd"));
    }

    /**
     * The bean name gives the WSDL its file name. Assembled by hand because
     * {@code DefaultWsdl11Definition} requires a suffix on request elements, and these have none.
     */
    @Bean("po")
    Wsdl11Definition wsdl(XsdSchema poSchema) {
        var types = new InliningXsdSchemaTypesProvider();
        types.setSchema(poSchema);

        var portTypes = new OperationPortTypes();
        portTypes.setPortTypeName("PoPort");

        var soap = new Soap11Provider();
        soap.setLocationUri("/ws");
        soap.setServiceName("PoService");

        var wsdl = new ProviderBasedWsdl4jDefinition();
        wsdl.setTargetNamespace(PoEndpoint.NAMESPACE);
        wsdl.setTypesProvider(types);
        wsdl.setMessagesProvider(new DefaultMessagesProvider());
        wsdl.setPortTypesProvider(portTypes);
        wsdl.setBindingsProvider(soap);
        wsdl.setServicesProvider(soap);
        return wsdl;
    }

    /** Operation {@code Name} takes element {@code Name} and answers with {@code NameResponse}. */
    private static final class OperationPortTypes extends AbstractPortTypesProvider {

        private static final String RESPONSE = "Response";

        @Override
        protected String getOperationName(Message message) {
            String name = message.getQName().getLocalPart();
            return isOutputMessage(message) ? name.substring(0, name.length() - RESPONSE.length()) : name;
        }

        @Override
        protected boolean isInputMessage(Message message) {
            return !isOutputMessage(message);
        }

        @Override
        protected boolean isOutputMessage(Message message) {
            return message.getQName().getLocalPart().endsWith(RESPONSE);
        }

        @Override
        protected boolean isFaultMessage(Message message) {
            return false;
        }
    }

    @Override
    public void addInterceptors(List<EndpointInterceptor> interceptors) {
        var validation = new PayloadValidatingInterceptor();
        validation.setXsdSchema(poSchema());
        try {
            validation.afterPropertiesSet();
        } catch (Exception e) {
            throw new IllegalStateException("Cannot read po.xsd", e);
        }
        interceptors.add(validation);
    }
}
