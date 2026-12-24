FROM maven:3.9.16-eclipse-temurin-21@sha256:99e61abcff91a9b1333463bd8451fb18495d6eba9250ac66a338b518f8278320 AS build
WORKDIR /build
COPY pom.xml .
RUN mvn -B -q dependency:go-offline
COPY src src
# The tests need Docker, so they run outside the image build.
RUN mvn -B -q package -Dmaven.test.skip=true

FROM eclipse-temurin:21.0.13.1_2-jre@sha256:29a28010cbba870b62ada5c495c258393aef8476c9ba886059de4901024bbd6b
RUN useradd --system erp
COPY --from=build /build/target/erp.jar /app/erp.jar
USER erp
EXPOSE 8080
ENTRYPOINT ["java", "-jar", "/app/erp.jar"]
