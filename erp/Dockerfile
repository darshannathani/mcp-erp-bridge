FROM maven:3.9-eclipse-temurin-21 AS build
WORKDIR /build
COPY pom.xml .
RUN mvn -B -q dependency:go-offline
COPY src src
# The tests need Docker, so they run outside the image build.
RUN mvn -B -q package -Dmaven.test.skip=true

FROM eclipse-temurin:21-jre
RUN useradd --system erp
COPY --from=build /build/target/erp.jar /app/erp.jar
USER erp
EXPOSE 8080
ENTRYPOINT ["java", "-jar", "/app/erp.jar"]
