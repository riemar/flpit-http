# flpit-http test and benchmark server (ASP.NET Core minimal API on Kestrel).
#   docker build -t flpit-http-testserver server/
#   docker run -d --rm -p 8765:8080 --cpus 2 flpit-http-testserver
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY TestServer.csproj Program.cs ./
RUN dotnet publish TestServer.csproj -c Release -o /app

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /app .
ENV ASPNETCORE_HTTP_PORTS=8080 DOTNET_gcServer=1
EXPOSE 8080
ENTRYPOINT ["dotnet", "flpit-http-testserver.dll"]
